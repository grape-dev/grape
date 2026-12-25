from __future__ import annotations

import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from src.domains.runtime.vcs.platform_card import (
    PlatformCardError,
    build_platform_card,
    invalidate_platform_card_cache,
)
from src.kernel.session_manager import db, db_lock


PRIVATE_CARD = {
    "name": "GitLab imom",
    "dialect": "gitlab",
    "host": "127.0.0.1:18080",
    "webhook_path": "/webhook/gitlab-imom",
    "event_header": "X-Gitlab-Event",
    "api_base": "http://127.0.0.1:18080/api/v4",
    "api_auth": "private_token",
    "webhook_verify": "token_compare",
    "clone_auth": "oauth2",
    "webhook_dialect": "gitlab_v4",
    "download_base": "http://127.0.0.1:18080",
}


@pytest.fixture()
def private_card():
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('vcs_providers_config', ?)",
            (json.dumps({"gitlab-imom": PRIVATE_CARD}),),
        )
        db.commit()
    invalidate_platform_card_cache()
    yield PRIVATE_CARD
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key='vcs_providers_config'")
        db.commit()
    invalidate_platform_card_cache()


def test_private_http_card_derives_scheme_aware_web_urls(private_card):
    card = build_platform_card("gitlab-imom", dict(PRIVATE_CARD))
    assert card.scheme == "http"

    from src.domains.mgmt import repo_web_urls

    assert repo_web_urls.repo_url(
        "gitlab-imom:imom/public/imom-code/test-grape"
    ) == "http://127.0.0.1:18080/imom/public/imom-code/test-grape"
    assert repo_web_urls.issue_url(
        "gitlab-imom:imom/public/imom-code/test-grape", 5
    ) == "http://127.0.0.1:18080/imom/public/imom-code/test-grape/-/issues/5"
    assert repo_web_urls.issue_path_segment(
        "gitlab-imom:imom/public/imom-code/test-grape") == "-/issues"
    assert repo_web_urls.issue_path_segment("gitcode:grape-dev/grape") == "issues"
    assert repo_web_urls.pr_url(
        "gitlab-imom:imom/public/imom-code/test-grape", 7
    ) == "http://127.0.0.1:18080/imom/public/imom-code/test-grape/-/merge_requests/7"


def test_builtin_platform_links_unchanged(private_card):
    from src.domains.mgmt import repo_web_urls
    from src.kernel.repo_key import issue_web_url

    assert repo_web_urls.repo_url("gitcode:grape-dev/grape") == "https://gitcode.com/grape-dev/grape"
    assert repo_web_urls.repo_url("github:acme/proj") == "https://github.com/acme/proj"
    assert repo_web_urls.repo_url("gitee:acme/proj") == "https://gitee.com/acme/proj"
    assert repo_web_urls.repo_url("gitlab:grp/sub/proj") == "https://gitlab.com/grp/sub/proj"
    assert issue_web_url("gitcode:o/r", 5) == "https://gitcode.com/o/r/issues/5"
    assert issue_web_url("gitlab:grp/sub/proj", 5) == "https://gitlab.com/grp/sub/proj/-/issues/5"


def test_member_repo_list_returns_web_url(private_card, monkeypatch):
    from src.api.deps import require_org_member
    from src.api.main import app
    import src.domains.platform.public as platform_public
    from src.domains.mgmt.auth import grape_account_db as gad
    from src.domains.mgmt.routes import repos as repos_route
    from src.domains.mgmt.user import db as user_db

    user = {"id": "u7910", "username": "u7910", "auth_type": "jwt", "org_id": 0}
    app.dependency_overrides[require_org_member] = lambda: user
    monkeypatch.setattr(repos_route, "_repo_listable_providers",
                        lambda: {"gitlab-imom"})
    monkeypatch.setattr(platform_public, "is_platform_visible", lambda p: True)
    monkeypatch.setattr(gad, "list_platform_links", lambda uid: [{
        "provider": "gitlab-imom", "source": "pat", "status": 1,
        "token_usable": True, "has_pat_token": True,
        "has_oauth_token": False, "external_login": "imom",
    }])
    cached = [{
        "repo_key": "gitlab-imom:imom/public/imom-code/test-grape",
        "full_name": "imom/public/imom-code/test-grape",
        "owner": "imom/public/imom-code", "name": "test-grape",
        "role": "Admin", "is_admin": 1, "created_at": "",
    }]
    monkeypatch.setattr(user_db, "get_user_repos", lambda uid: list(cached))
    monkeypatch.setattr(user_db, "get_user_repos_synced_at",
                        lambda uid: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    monkeypatch.setattr(user_db, "save_user_repos", lambda uid, repos, **kw: True)
    monkeypatch.setattr(repos_route, "_start_stale_probe_async", lambda *a, **kw: None)
    try:
        r = TestClient(app).get("/api/repos/member")
    finally:
        app.dependency_overrides.clear()

    assert r.status_code == 200, r.text
    rows = r.json()["repos"]
    assert [row["repo_key"] for row in rows] == [
        "gitlab-imom:imom/public/imom-code/test-grape"
    ]
    assert rows[0]["web_url"] == (
        "http://127.0.0.1:18080/imom/public/imom-code/test-grape"
    )


def test_subgroup_routes_match_multi_segment_owner():
    from src.api import git_proxy, git_repo_api
    from src.domains.insight.routes import dashboard
    from src.domains.mgmt.routes import agents, repos, scenes
    from src.domains.runtime.routes import events, issues, pipeline

    cases = [
        (dashboard.router, "/api/dashboard/imom/public/imom-code/test-grape",
         "/api/dashboard/{owner:path}/{repo}"),
        (pipeline.router, "/api/pipeline/imom/public/imom-code/test-grape",
         "/api/pipeline/{owner:path}/{repo}"),
        (events.router, "/api/events/imom/public/imom-code/test-grape",
         "/api/events/{owner:path}/{repo}"),
        (issues.router, "/api/issues/imom/public/imom-code/test-grape",
         "/api/issues/{owner:path}/{repo}"),
        (scenes.router, "/api/scenes/branches/imom/public/imom-code/test-grape",
         "/api/scenes/branches/{owner:path}/{repo}"),
        (repos.router, "/api/repos/deploy-url/imom/public/imom-code/test-grape",
         "/api/repos/deploy-url/{owner:path}/{repo_name}"),
        (repos.router, "/api/repos/imom/public/imom-code/test-grape/project-info",
         "/api/repos/{owner:path}/{repo}/project-info"),
        (git_repo_api.router, "/api/git-repo/imom/public/imom-code/test-grape/branches",
         "/api/git-repo/{owner:path}/{repo}/branches"),
        (git_proxy.router, "/api/git-proxy/imom/public/imom-code/test-grape/info/refs",
         "/api/git-proxy/{owner:path}/{repo}/info/refs"),
        (agents.router, "/api/agents/devops/imom/public/imom-code/test-grape",
         "/api/agents/{name}/{owner:path}/{repo}"),
    ]
    for router, request_path, variant in cases:
        route = next((r for r in router.routes if getattr(r, "path", "") == variant), None)
        assert route is not None, f"missing subgroup variant {variant}"
        assert route.include_in_schema is False, f"{variant} must stay out of OpenAPI"
        match, child = route.matches({
            "type": "http", "method": "GET", "path": request_path,
            "root_path": "", "scheme": "http", "query_string": b"", "headers": [],
        })
        assert match.name == "FULL", f"{request_path} did not match {variant}"
        assert child["path_params"]["owner"] == "imom/public/imom-code"
        assert child["path_params"][
            "repo_name" if "repo_name" in child["path_params"] else "repo"
        ] == "test-grape"


def test_provider_resolution_uses_real_provider(private_card, monkeypatch):
    from src.kernel.repo_key import (
        provider_for_repo,
        reset_request_repo_key,
        set_request_repo_key,
        validate_owner_repo,
    )

    assert validate_owner_repo(
        "imom/public/imom-code", "test-grape", provider="gitlab-imom"
    ) == ""
    assert validate_owner_repo(
        "imom/public/imom-code", "test-grape", provider="gitcode"
    ) == "INVALID_REPO_FULL_NAME"

    token = set_request_repo_key(
        "gitlab-imom:imom/public/imom-code/test-grape"
    )
    try:
        assert provider_for_repo("imom/public/imom-code/test-grape") == "gitlab-imom"
        assert validate_owner_repo(
            "imom/public/imom-code", "test-grape"
        ) == ""
        from src.kernel.repo_key import resolve_repo_identity
        resolved = resolve_repo_identity("imom/public/imom-code/test-grape")
        assert resolved["full_name"] == "imom/public/imom-code/test-grape"
        assert resolved["error"] == ""
    finally:
        reset_request_repo_key(token)

    assert provider_for_repo(
        "imom/public/imom-code/test-grape",
        repo_key="gitlab-imom:imom/public/imom-code/test-grape",
    ) == "gitlab-imom"

    from starlette.requests import Request
    from src.api import git_repo_api

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/git-repo/imom/public/imom-code/test-grape/branches",
        "raw_path": b"/api/git-repo/imom/public/imom-code/test-grape/branches",
        "query_string": b"repo_key=gitlab-imom%3Aimom%2Fpublic%2Fimom-code%2Ftest-grape",
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
        "path_params": {"owner": "imom/public/imom-code", "repo": "test-grape"},
    }
    assert git_repo_api._provider(Request(scope), {"repo_key": ""}) == "gitlab-imom"

    header_scope = dict(scope)
    header_scope["query_string"] = b""
    header_scope["headers"] = [
        (b"x-repo-key", b"gitlab-imom:imom/public/imom-code/test-grape")
    ]
    assert git_repo_api._provider(Request(header_scope), {"repo_key": ""}) == "gitlab-imom"

def _public_card() -> dict:
    return {
        "name": "GitLab public",
        "dialect": "gitlab",
        "host": "gitlab.example.com",
        "webhook_path": "/webhook/public-gitlab",
        "event_header": "X-Gitlab-Event",
        "api_base": "https://gitlab.example.com/api/v4",
        "api_auth": "private_token",
        "webhook_verify": "token_compare",
        "clone_auth": "oauth2",
        "webhook_dialect": "gitlab_v4",
        "download_base": "https://gitlab.example.com",
    }


def test_public_http_instance_urls_rejected():
    base = _public_card()
    assert build_platform_card("public-gitlab", base).scheme == "https"
    with pytest.raises(PlatformCardError):
        build_platform_card("public-gitlab", {**base, "scheme": "http"})
    with pytest.raises(PlatformCardError):
        build_platform_card(
            "public-gitlab", {**base, "api_base": "http://gitlab.example.com/api/v4"}
        )
    with pytest.raises(PlatformCardError):
        build_platform_card(
            "public-gitlab", {**base, "download_base": "http://gitlab.example.com"}
        )


def test_private_card_public_http_endpoints_rejected():
    card = dict(PRIVATE_CARD)
    card["api_base"] = "http://gitlab.example.com/api/v4"
    with pytest.raises(PlatformCardError):
        build_platform_card("gitlab-imom", card)
    card = dict(PRIVATE_CARD)
    card["download_base"] = "http://gitlab.example.com"
    with pytest.raises(PlatformCardError):
        build_platform_card("gitlab-imom", card)


def test_public_host_with_private_http_endpoint_rejected():
    base = _public_card()
    with pytest.raises(PlatformCardError):
        build_platform_card(
            "public-gitlab",
            {**base, "api_base": "http://127.0.0.1:18080/api/v4"},
        )
    with pytest.raises(PlatformCardError):
        build_platform_card(
            "public-gitlab",
            {**base, "download_base": "http://127.0.0.1:18080"},
        )


def test_numeric_single_label_hosts_rejected():
    base = _public_card()
    for host in ("134744072", "0x7f000001", "7f000001"):
        with pytest.raises(PlatformCardError):
            build_platform_card(
                "public-gitlab",
                {
                    **base,
                    "host": host,
                    "api_base": f"http://{host}/api/v4",
                    "download_base": f"http://{host}",
                },
            )


def test_provider_token_authority_overrides_repo_key_hint(private_card):
    from starlette.requests import Request
    from src.api import git_repo_api

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/git-repo/imom/public/imom-code/test-grape/branches",
        "raw_path": b"/api/git-repo/imom/public/imom-code/test-grape/branches",
        "query_string": (
            b"repo_key=gitlab-imom%3Aimom%2Fpublic%2Fimom-code%2Ftest-grape"
        ),
        "headers": [],
        "scheme": "https",
        "server": ("testserver", 443),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
        "path_params": {"owner": "imom/public/imom-code", "repo": "test-grape"},
    }
    request = Request(scope)
    assert git_repo_api._provider(
        request, {"repo_key": "gitcode:imom/public/imom-code/test-grape"}
    ) == "gitcode"
    assert git_repo_api._provider(
        request, {"repo_key": "gitlab-imom:imom/public/imom-code/test-grape"}
    ) == "gitlab-imom"


# 钉住子组写端点的路由变体总数：新增/删除写路由时需同步确认，防路由缺失被静默放过。
EXPECTED_SUBGROUP_WRITE_VARIANTS = 61  # + 7867 合入的 /repos/{owner}/{repo}/vcs-role/refresh


def test_all_subgroup_write_route_variants_match():
    import re
    from fastapi.routing import APIRoute
    from src.api import git_proxy, git_repo_api
    from src.domains.insight.routes import dashboard
    from src.domains.mgmt.routes import agents, repos, scenes
    from src.domains.runtime.routes import events, issues, pipeline

    routers = [
        dashboard.router, pipeline.router, events.router, issues.router,
        scenes.router, repos.router, agents.router, git_repo_api.router,
        git_proxy.router,
    ]
    variants = []
    for router in routers:
        for route in router.routes:
            if not isinstance(route, APIRoute):
                continue
            path = str(getattr(route, "path", "") or "")
            if "{owner:path}" not in path:
                continue
            methods = [
                str(m).upper() for m in (route.methods or ())
                if str(m).upper() not in ("HEAD", "OPTIONS")
            ]
            if not methods or not any(m != "GET" for m in methods):
                continue
            variants.append((route, path, methods))
    assert len(variants) == EXPECTED_SUBGROUP_WRITE_VARIANTS
    from src.api.main import app
    from fastapi.testclient import TestClient
    client = TestClient(app)
    for route, path, methods in variants:
        assert route.include_in_schema is False
        concrete = path.replace("{owner:path}", "imom/public/imom-code")
        concrete = concrete.replace("{repo_name}", "test-grape").replace("{repo}", "test-grape")
        concrete = re.sub(r"\{[^}]+\}", "x", concrete)
        for method in methods:
            match, child = route.matches({
                "type": "http", "method": method, "path": concrete,
                "root_path": "", "scheme": "http", "query_string": b"", "headers": [],
            })
            assert match.name == "FULL", f"{method} {concrete} did not match {path}"
            assert child["path_params"]["owner"] == "imom/public/imom-code"
            response = client.request(method, concrete, json={})
            assert response.status_code not in (404, 405), (
                f"{method} {concrete} did not reach handler: {response.status_code}"
            )

def test_private_http_rejects_public_urls():
    from src.domains.runtime.vcs.platform_card import PlatformCardError

    with pytest.raises(PlatformCardError):
        build_platform_card("gitlab-public-http", {
            "dialect": "gitlab",
            "host": "gitlab.example.com",
            "scheme": "http",
            "api_base": "http://gitlab.example.com/api/v4",
        })
    with pytest.raises(PlatformCardError):
        build_platform_card("gitlab-private-public-api", {
            "dialect": "gitlab",
            "host": "192.168.175.208",
            "api_base": "http://gitlab.example.com/api/v4",
        })


def test_subgroup_routes_do_not_shadow_issue_list_or_detail(monkeypatch):
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing

    monkeypatch.setattr(
        subgroup_routing, "_related_managed_paths",
        lambda candidate, raw_path: frozenset({
            "imom/public/imom-code/test-grape",
            "group/sub/repo",
        }),
    )

    def winner(path, headers=()):
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": list(headers),
        }
        for route in issues.router.routes:
            match, child = route.matches(scope)
            if match.name == "FULL":
                return getattr(getattr(route, "endpoint", None), "__name__", None), child.get("path_params")
        return None, None

    assert winner("/api/issues/imom/public/imom-code/test-grape") == (
        "list_repo_issues",
        {"owner": "imom/public/imom-code", "repo": "test-grape"},
    )
    assert winner("/api/issues/imom/public/imom-code/test-grape/7") == (
        "get_issue_detail",
        {"owner": "imom/public/imom-code", "repo": "test-grape", "number": "7"},
    )
    assert winner("/api/issues/group/sub/repo", headers=(
        (b"x-repo-key", b"gitlab-imom:group/sub/repo"),
    )) == ("list_repo_issues", {"owner": "group/sub", "repo": "repo"})
    assert winner("/api/issues/group/sub/repo/5", headers=(
        (b"x-repo-key", b"gitlab-imom:group/sub/repo"),
    )) == (
        "get_issue_detail",
        {"owner": "group/sub", "repo": "repo", "number": "5"},
    )


def test_private_http_pat_create_url_follows_endpoint_scheme(private_card):
    card = build_platform_card("gitlab-imom", dict(PRIVATE_CARD))
    assert card.scheme == "http"
    assert card.pat_create_url == (
        "http://127.0.0.1:18080/-/user_settings/personal_access_tokens"
    )


def test_platform_descriptors_pat_uses_card_scheme(monkeypatch):
    from src.domains.platform import registry
    from src.domains.runtime import public as runtime_public

    card = build_platform_card("gitlab-http", dict(PRIVATE_CARD))
    monkeypatch.setattr(runtime_public, "list_vcs_platforms",
                        lambda: ["gitlab-http"])
    monkeypatch.setattr(
        runtime_public, "get_platform_card",
        lambda p: card if p == "gitlab-http" else None,
    )
    rows = registry._descriptors_from_cards()
    row = next(r for r in rows if r["provider"] == "gitlab-http")
    assert row["scheme"] == "http"
    assert row["pat_create_url"] == card.pat_create_url
    assert row["pat_create_url"].startswith("http://127.0.0.1:18080/")


def test_platform_descriptors_table_pat_fallback_uses_scheme(monkeypatch):
    from types import SimpleNamespace
    import sqlalchemy.orm as sa_orm
    import src.domains.platform.importer as platform_importer
    import src.kernel.persistence.engine as persistence_engine
    from src.kernel.persistence.repositories_platform_object import RepoPlatformRepo
    from src.domains.platform import registry

    row = SimpleNamespace(
        enabled=1, provider="gitlab-http", name="GitLab HTTP",
        host="127.0.0.1:18080", pat_create_url="",
        api_base="http://127.0.0.1:18080/api/v4",
        download_base="http://127.0.0.1:18080",
        dialect="gitlab", brand_color="",
    )

    class FakeSession:
        def __init__(self, engine):
            self.engine = engine

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(sa_orm, "Session", FakeSession)
    monkeypatch.setattr(platform_importer, "is_table_backed", lambda: True)
    monkeypatch.setattr(persistence_engine, "get_engine", lambda: object())
    monkeypatch.setattr(RepoPlatformRepo, "list_all", lambda s: [row])
    rows = registry._descriptors_from_tables()
    assert rows is not None
    assert rows[0]["scheme"] == "http"
    assert rows[0]["pat_create_url"] == (
        "http://127.0.0.1:18080/-/user_settings/personal_access_tokens"
    )


def test_custom_card_endpoint_host_mismatch_warns(caplog):
    import logging
    base = _public_card()
    raw = {**base, "api_base": "https://api.gitlab.example.com/api/v4"}
    with caplog.at_level(logging.WARNING):
        card = build_platform_card("custom-gitlab", raw)
    assert card.host == "gitlab.example.com"
    assert any("differs from card host" in rec.message for rec in caplog.records)


def test_subgroup_route_registry_beats_forged_hint(monkeypatch):
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing

    monkeypatch.setattr(
        subgroup_routing, "_related_managed_paths",
        lambda candidate, raw_path: frozenset({
            "imom/public/imom-code/test-grape",
        }),
    )

    def winner(path, headers=()):
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": list(headers),
        }
        for route in issues.router.routes:
            match, child = route.matches(scope)
            if match.name == "FULL":
                return (
                    getattr(getattr(route, "endpoint", None), "__name__", None),
                    child.get("path_params"),
                )
        return None, None

    assert winner(
        "/api/issues/imom/public/imom-code/test-grape",
        headers=((b"x-repo-key", b"gitlab-imom:evil/forged"),),
    ) == (
        "list_repo_issues",
        {"owner": "imom/public/imom-code", "repo": "test-grape"},
    )


def test_subgroup_route_db_error_still_prefers_issue_list(monkeypatch):
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing

    monkeypatch.setattr(
        subgroup_routing, "_related_managed_paths",
        lambda candidate, raw_path: None,
    )

    def winner(path):
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [],
        }
        for route in issues.router.routes:
            match, child = route.matches(scope)
            if match.name == "FULL":
                return (
                    getattr(getattr(route, "endpoint", None), "__name__", None),
                    child.get("path_params"),
                )
        return None, None

    assert winner("/api/issues/imom/public/imom-code/test-grape") == (
        "list_repo_issues",
        {"owner": "imom/public/imom-code", "repo": "test-grape"},
    )
    assert winner("/api/issues/imom/public/imom-code/test-grape/7") == (
        "get_issue_detail",
        {"owner": "imom/public/imom-code", "repo": "test-grape", "number": "7"},
    )


def test_subgroup_routing_cache_ttl_env_controls_caching(monkeypatch):
    import src.kernel.subgroup_routing as subgroup_routing

    calls = []

    def related(candidate, raw_path):
        calls.append((candidate, raw_path))
        return frozenset({candidate})

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", related)
    child = {"path_params": {"owner": "group/sub", "repo": "repo"}}
    scope = {"path": "/api/issues/group/sub/repo", "query_string": b"", "headers": []}

    monkeypatch.delenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", raising=False)
    subgroup_routing._PATH_DECISIONS.clear()
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 2

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    subgroup_routing._PATH_DECISIONS.clear()
    calls.clear()
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 1

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "not-a-number")
    subgroup_routing._PATH_DECISIONS.clear()
    calls.clear()
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 2

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    subgroup_routing._PATH_DECISIONS.clear()
    calls.clear()

    def failing(candidate, raw_path):
        calls.append((candidate, raw_path))
        return None

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", failing)
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 2
    # 详情 URL 在 DB 不可用时也不能被贪婪列表路由当成 repo=7 抢走。
    scope = {
        "type": "http", "method": "GET",
        "path": "/api/issues/imom/public/imom-code/test-grape/7",
        "root_path": "", "scheme": "http", "query_string": b"", "headers": [],
    }
    full = []
    for route in issues.router.routes:
        match, child = route.matches(scope)
        if match.name == "FULL":
            full.append((
                getattr(getattr(route, "endpoint", None), "__name__", None),
                child.get("path_params"),
            ))
    assert full == [(
        "get_issue_detail",
        {"owner": "imom/public/imom-code", "repo": "test-grape", "number": "7"},
    )]


def test_custom_card_http_endpoint_host_port_mismatch_rejected():
    card = dict(PRIVATE_CARD)
    card["host"] = "127.0.0.1:18080"
    card["api_base"] = "http://127.0.0.1:19000/api/v4"
    with pytest.raises(PlatformCardError, match="同主机同端口"):
        build_platform_card("gitlab-imom", card)


def test_custom_card_https_endpoint_port_mismatch_warns_allowed(caplog):
    import logging
    card = {
        "name": "GitLab proxy",
        "dialect": "gitlab",
        "host": "gitlab.example.com:8443",
        "webhook_path": "/webhook/custom-gitlab-proxy",
        "event_header": "X-Gitlab-Event",
        "api_base": "https://gitlab.example.com:9443/api/v4",
        "download_base": "https://gitlab.example.com:8443",
        "api_auth": "private_token",
        "webhook_verify": "token_compare",
        "clone_auth": "oauth2",
        "webhook_dialect": "gitlab_v4",
    }
    with caplog.at_level(logging.WARNING):
        built = build_platform_card("custom-gitlab-proxy", card)
    assert built.host == "gitlab.example.com:8443"
    assert any(
        "api_base" in rec.message and "differs from card host" in rec.message
        for rec in caplog.records
    )


def test_provider_http_route_token_authority_blocks_cross_provider_slippage(
    private_card, monkeypatch
):
    from src.api.main import app
    from src.api import git_repo_api

    monkeypatch.setattr(
        git_repo_api, "_repo_token",
        lambda owner, repo, user, p="": "test-token",
    )
    seen = []

    def fake_vcs_req(p, method, url, token=None):
        seen.append(p)
        return {"ok": True}

    monkeypatch.setattr(git_repo_api, "_vcs_req", fake_vcs_req)
    app.dependency_overrides[git_repo_api.get_current_user_or_api_key] = (
        lambda: {"repo_key": "gitcode:imom/public/imom-code/test-grape"}
    )
    try:
        r = TestClient(app).get(
            "/api/git-repo/imom/public/imom-code/test-grape"
            "?repo_key=gitlab-imom:imom/public/imom-code/test-grape"
        )
        assert r.status_code == 200, r.text
        assert seen[-1] == "gitcode"
        app.dependency_overrides[git_repo_api.get_current_user_or_api_key] = (
            lambda: {"repo_key": "gitlab-imom:imom/public/imom-code/test-grape"}
        )
        r = TestClient(app).get(
            "/api/git-repo/imom/public/imom-code/test-grape"
            "?repo_key=gitcode:imom/public/imom-code/test-grape"
        )
        assert r.status_code == 200, r.text
        assert seen[-1] == "gitlab-imom"
    finally:
        app.dependency_overrides.clear()


def test_scheme_config_field_is_valid_and_pat_download_follow_scheme(tmp_path):
    import src.domains.runtime.vcs.platform_card as pc
    from src.kernel.persistence.models_platform_object import RepoPlatformModel

    assert "scheme" in {c.name for c in RepoPlatformModel.__table__.columns}
    cfg = {
        "name": "GitLab http",
        "dialect": "gitlab",
        "host": "127.0.0.1:18080",
        "scheme": "http",
        "api_base": "http://127.0.0.1:18080/api/v4",
        "webhook_path": "/webhook/gitlab-http-cfg",
        "event_header": "X-Gitlab-Event",
        "webhook_dialect": "gitlab_v4",
        "webhook_verify": "token_compare",
    }
    (tmp_path / "gitlab-http-cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    raws = pc._builtin_raws_from_dir(str(tmp_path))
    assert "gitlab-http-cfg" in raws, raws
    card = pc.build_platform_card("gitlab-http-cfg", cfg)
    assert card.scheme == "http"
    assert card.download_base == "http://127.0.0.1:18080"
    assert card.pat_create_url == (
        "http://127.0.0.1:18080/-/user_settings/personal_access_tokens"
    )


def test_private_http_clone_and_env_urls_follow_card_scheme(private_card):
    from src.domains.runtime.vcs.clone_endpoint import clone_params, clone_url
    from src.domains.runtime.pipeline.dispatch_env_declaration import _repo_git_url

    rk = "gitlab-imom:imom/public/imom-code/test-grape"
    expected = "http://127.0.0.1:18080/imom/public/imom-code/test-grape.git"
    assert clone_url(rk) == expected
    assert clone_params(rk, "test-token")["clone_url"] == expected
    assert _repo_git_url(rk) == expected


def test_subgroup_routing_cache_ttl_env_controls_caching(monkeypatch):
    import src.kernel.subgroup_routing as subgroup_routing

    calls = []

    def related(candidate, raw_path):
        calls.append((candidate, raw_path))
        return frozenset({candidate})

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", related)
    child = {"path_params": {"owner": "group/sub", "repo": "repo"}}
    scope = {"path": "/api/issues/group/sub/repo", "query_string": b"", "headers": []}

    monkeypatch.delenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", raising=False)
    subgroup_routing._PATH_DECISIONS.clear()
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 2

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    subgroup_routing._PATH_DECISIONS.clear()
    calls.clear()
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 1

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "not-a-number")
    subgroup_routing._PATH_DECISIONS.clear()
    calls.clear()
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 2

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    subgroup_routing._PATH_DECISIONS.clear()
    calls.clear()

    def failing(candidate, raw_path):
        calls.append((candidate, raw_path))
        return None

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", failing)
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(calls) == 2


def test_subgroup_routing_ordinary_repo_paths_skip_managed_lookup(monkeypatch):
    from src.api import git_repo_api
    from src.domains.runtime.routes import issues


def test_legacy_table_driven_gitee_card_keeps_pulls_pr_path():
    from src.domains.runtime.vcs import card_sources
    from src.domains.runtime.vcs.platform_card import build_platform_card
    raw = {
        "name": "Gitee", "dialect": "github", "host": "gitee.com",
        "api_base": "https://gitee.com/api/v5", "api_auth": "query_token",
        "webhook_path": "/webhook/gitee", "event_header": "X-Gitee-Event",
        "webhook_verify": "token_compare", "clone_auth": "basic_password",
    }
    card = build_platform_card("gitee", dict(raw))
    assert card.pr_web_path == "pulls"
    # 表/契约整卡缺少后增能力位时回落文件卡声明（任意自定义平台通用）
    merged = card_sources.PlatformCardAssembler._credential_fields_from_base(
        {"host": "git.example.com", "dialect": "github"},
        {"pr_web_path": "pulls", "scheme": "http"},
    )
    assert merged["pr_web_path"] == "pulls"
    assert merged["scheme"] == "http"


def test_provider_for_repo_uses_mgmt_projection_loader(monkeypatch):
    from src.kernel import repo_key
    import src.kernel.subgroup_routing as subgroup_routing

    seen = []

    def _loader(keys):
        seen.append(tuple(keys))
        return frozenset({"gitlab-imom:group/sub/repo"})

    monkeypatch.setattr(repo_key, "_catalog_providers",
                        lambda: ["gitlab-imom", "gitcode", "github"])
    monkeypatch.setattr(subgroup_routing, "_MANAGED_REPO_KEYS_LOADER", _loader)
    assert repo_key.provider_for_repo("group/sub/repo") == "gitlab-imom"
    assert seen


def test_path_decision_cache_key_keeps_real_repo_segments():
    import src.kernel.subgroup_routing as subgroup_routing

    k1 = subgroup_routing._decision_cache_key(
        "group/sub", "api/issues/group/sub/project-1",
        "/api/issues/{owner:path}/{repo}",
    )
    k2 = subgroup_routing._decision_cache_key(
        "group/sub", "api/issues/group/sub/project-2",
        "/api/issues/{owner:path}/{repo}",
    )
    assert k1 != k2
    k3 = subgroup_routing._decision_cache_key(
        "group/sub/project", "api/issues/group/sub/project/7",
        "/api/issues/{owner:path}/{repo}/{number}",
    )
    k4 = subgroup_routing._decision_cache_key(
        "group/sub/project", "api/issues/group/sub/project/8",
        "/api/issues/{owner:path}/{repo}/{number}",
    )
    assert k3 == k4


def test_subgroup_routing_cache_max_entries_env(monkeypatch):
    from src.api import git_repo_api
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing

    calls = []

    def failing(candidate, raw_path):
        calls.append((candidate, raw_path))
        raise AssertionError("managed_repos lookup on ordinary repo path")

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", failing)

    def winner(routes, path):
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [],
        }
        for route in routes:
            match, child = route.matches(scope)
            if match.name == "FULL":
                return (
                    getattr(getattr(route, "endpoint", None), "__name__", None),
                    child.get("path_params"),
                )
        return None, None

    assert winner(issues.router.routes, "/api/issues/owner/repo") == (
        "list_repo_issues", {"owner": "owner", "repo": "repo"},
    )
    assert winner(issues.router.routes, "/api/issues/owner/repo/7") == (
        "get_issue_detail", {"owner": "owner", "repo": "repo", "number": "7"},
    )
    winner(git_repo_api.router.routes, "/api/git-repo/owner/repo/issues/7")
    assert calls == []


def test_subgroup_routing_cache_bounded_and_lookup_outside_lock(monkeypatch):
    import src.kernel.subgroup_routing as subgroup_routing

    lock_free = []

    def related(candidate, raw_path):
        acquired = subgroup_routing._PATH_DECISIONS_LOCK.acquire(blocking=False)
        lock_free.append(acquired)
        if acquired:
            subgroup_routing._PATH_DECISIONS_LOCK.release()
        return frozenset({candidate})

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", related)
    subgroup_routing._PATH_DECISIONS.clear()
    child = {"path_params": {"owner": "group/sub", "repo": "repo"}}
    limit = subgroup_routing._PATH_DECISIONS_MAX

    def label(index):
        chars = []
        while index:
            index, rem = divmod(index - 1, 26)
            chars.append(chr(97 + rem))
        return "".join(reversed(chars)) or "a"

    try:
        for index in range(1, limit * 2 + 1):
            scope = {
                "path": f"/api/issues/group/sub/repo/issues/{label(index)}",
                "query_string": b"", "headers": [],
            }
            assert subgroup_routing._repo_params_allowed(child, scope) is True
        assert len(subgroup_routing._PATH_DECISIONS) <= limit
        assert lock_free and all(lock_free)
    finally:
        subgroup_routing._PATH_DECISIONS.clear()


def test_subgroup_routing_ordinary_request_throughput(monkeypatch):
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing
    import time

    def failing(candidate, raw_path):
        raise AssertionError("managed_repos lookup on ordinary repo path")

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", failing)
    routes = issues.router.routes
    paths = (
        "/api/issues/owner/repo",
        "/api/issues/owner/repo/7",
    )
    iterations = 200
    latencies = []
    start = time.perf_counter()
    for index in range(iterations):
        path = paths[index % len(paths)]
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [],
        }
        t0 = time.perf_counter()
        matched = None
        for route in routes:
            match, _child = route.matches(scope)
            if match.name == "FULL":
                matched = route
                break
        latencies.append((time.perf_counter() - t0) * 1000)
        assert matched is not None
    elapsed = time.perf_counter() - start
    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert iterations / elapsed >= 50
    assert p95 < 200


    def related(candidate, raw_path):
        calls.append(candidate)
        return frozenset({candidate})

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", related)
    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_MAX_ENTRIES", "2")
    subgroup_routing._PATH_DECISIONS.clear()
    for repo in ("repo-a", "repo-b", "repo-c"):
        child = {"path_params": {"owner": "group/sub", "repo": repo}}
        scope = {"path": f"/api/issues/group/sub/{repo}",
                 "query_string": b"", "headers": []}
        assert subgroup_routing._repo_params_allowed(child, scope) is True
    assert len(subgroup_routing._PATH_DECISIONS) <= 2
def test_subgroup_routing_ordinary_repo_paths_skip_managed_lookup(monkeypatch):
    from src.api import git_repo_api
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing

    calls = []

    def failing(candidate, raw_path):
        calls.append((candidate, raw_path))
        raise AssertionError("managed_repos lookup on ordinary repo path")

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", failing)

    def winner(routes, path):
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [],
        }
        for route in routes:
            match, child = route.matches(scope)
            if match.name == "FULL":
                return (
                    getattr(getattr(route, "endpoint", None), "__name__", None),
                    child.get("path_params"),
                )
        return None, None

    assert winner(issues.router.routes, "/api/issues/owner/repo") == (
        "list_repo_issues", {"owner": "owner", "repo": "repo"},
    )
    assert winner(issues.router.routes, "/api/issues/owner/repo/7") == (
        "get_issue_detail", {"owner": "owner", "repo": "repo", "number": "7"},
    )
    winner(git_repo_api.router.routes, "/api/git-repo/owner/repo/issues/7")
    assert calls == []


def test_subgroup_routing_cache_bounded_and_lookup_outside_lock(monkeypatch):
    import src.kernel.subgroup_routing as subgroup_routing

    lock_free = []

    def related(candidate, raw_path):
        acquired = subgroup_routing._PATH_DECISIONS_LOCK.acquire(blocking=False)
        lock_free.append(acquired)
        if acquired:
            subgroup_routing._PATH_DECISIONS_LOCK.release()
        return frozenset({candidate})

    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_TTL", "30")
    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", related)
    subgroup_routing._PATH_DECISIONS.clear()
    child = {"path_params": {"owner": "group/sub", "repo": "repo"}}
    monkeypatch.setenv("GRAPE_SUBGROUP_ROUTING_CACHE_MAX_ENTRIES", "32")
    limit = 32

    def label(index):
        chars = []
        while index:
            index, rem = divmod(index - 1, 26)
            chars.append(chr(97 + rem))
        return "".join(reversed(chars)) or "a"

    try:
        for index in range(1, limit * 2 + 1):
            scope = {
                "path": f"/api/issues/group/sub/repo/issues/{label(index)}",
                "query_string": b"", "headers": [],
            }
            assert subgroup_routing._repo_params_allowed(child, scope) is True
        assert len(subgroup_routing._PATH_DECISIONS) <= limit
        assert lock_free and all(lock_free)
    finally:
        subgroup_routing._PATH_DECISIONS.clear()


def test_subgroup_routing_ordinary_request_throughput(monkeypatch):
    from src.domains.runtime.routes import issues
    import src.kernel.subgroup_routing as subgroup_routing
    import time

    def failing(candidate, raw_path):
        raise AssertionError("managed_repos lookup on ordinary repo path")

    monkeypatch.setattr(subgroup_routing, "_related_managed_paths", failing)
    routes = issues.router.routes
    paths = (
        "/api/issues/owner/repo",
        "/api/issues/owner/repo/7",
    )
    iterations = 200
    latencies = []
    start = time.perf_counter()
    for index in range(iterations):
        path = paths[index % len(paths)]
        scope = {
            "type": "http", "method": "GET", "path": path,
            "root_path": "", "scheme": "http", "query_string": b"",
            "headers": [],
        }
        t0 = time.perf_counter()
        matched = None
        for route in routes:
            match, _child = route.matches(scope)
            if match.name == "FULL":
                matched = route
                break
        latencies.append((time.perf_counter() - t0) * 1000)
        assert matched is not None
    elapsed = time.perf_counter() - start
    latencies.sort()
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert iterations / elapsed >= 50
    assert p95 < 200



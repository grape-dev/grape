import pytest

import src.domains.mgmt.vcs as _vcs_mod
from src.domains.mgmt.user.namespaces import (
    KIND_ORG,
    KIND_PERSONAL,
    KIND_UNKNOWN,
    NamespaceNotVisible,
    NamespaceRef,
    assert_owner_visible,
    classify_namespace_kind,
    compose_namespaces,
    listable_providers,
    namespace_paths,
)


def test_kind_classification_is_whitelist():
    assert classify_namespace_kind("personal") == KIND_PERSONAL
    assert classify_namespace_kind("user") == KIND_PERSONAL
    assert classify_namespace_kind("org") == KIND_ORG
    assert classify_namespace_kind("group") == KIND_ORG
    for unknown in ("", "team", "enterprise", None):
        assert classify_namespace_kind(unknown) == KIND_UNKNOWN


def test_namespace_ref_normalizes_payload_type():
    ref = NamespaceRef(provider="gitlab", path="grp/sub", name="SUB", kind="group")
    payload = ref.as_payload()
    assert payload["type"] == KIND_ORG and payload["login"] == "grp/sub"
    personal = NamespaceRef(provider="gitee", path="alice", name="Alice", kind="user")
    assert personal.as_payload()["type"] == KIND_PERSONAL and personal.is_personal


def test_compose_puts_personal_first_and_dedupes_account():
    refs = compose_namespaces("gitlab", {"login": "alice", "name": "Alice"}, [
        {"path": "grp", "name": "GRP"},
        {"path": "alice", "name": "Alice"},
        {"path": "", "name": "broken"},
    ])
    assert [r.path for r in refs] == ["alice", "grp"]
    assert refs[0].is_personal and refs[1].is_org


def test_listable_providers_cover_gitlab_and_gitee():
    providers = listable_providers()
    assert {"gitcode", "github", "gitlab", "gitee"} <= set(providers)


def test_gitee_lister_uses_card_http_capability(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod
    import src.kernel.token_resolver as tr

    class _Prov:
        def _http(self, method, path, token):
            assert path.startswith("/user/orgs")
            return [{"login": "grp", "name": "GRP", "avatar_url": ""},
                    {"login": "", "name": "broken"}]

    monkeypatch.setattr(_vcs_mod, "create_provider", lambda p: _Prov())
    refs = ns_mod.list_org_namespaces("gitee", "tok")
    assert [r.path for r in refs] == ["grp"] and refs[0].kind == KIND_ORG


def test_assert_owner_visible_accepts_personal_and_org(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod

    monkeypatch.setattr(ns_mod, "namespace_paths",
                        lambda provider, token, account=None: {"alice", "grp/sub"})
    assert_owner_visible("gitlab", "tok", "alice", {"login": "alice"})
    assert_owner_visible("gitlab", "tok", "grp/sub", {"login": "alice"})
    assert_owner_visible("gitlab", "tok", "", {"login": "alice"})


def test_assert_owner_visible_rejects_unknown_namespace(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod

    monkeypatch.setattr(ns_mod, "namespace_paths", lambda *a, **k: {"alice"})
    with pytest.raises(NamespaceNotVisible) as exc:
        assert_owner_visible("gitlab", "tok", "someone-else", {"login": "alice"})
    assert "不在当前账号可用的空间清单内" in str(exc.value)


def test_namespace_paths_shape(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod

    monkeypatch.setattr(ns_mod, "list_org_namespaces",
                        lambda provider, token: [NamespaceRef(provider, "grp", "GRP", kind="org")])
    assert namespace_paths("gitlab", "tok", {"login": "alice"}) == {"alice", "grp"}


def test_route_guard_maps_domain_error_to_400(monkeypatch):
    from fastapi import HTTPException

    from src.domains.mgmt.routes import repos as repos_route
    import src.domains.mgmt.user.namespaces as ns_mod

    def _boom(*a, **k):
        raise NamespaceNotVisible("gitlab: 所属空间 nope 不在当前账号可用的空间清单内")

    monkeypatch.setattr(ns_mod, "assert_owner_visible", _boom)
    with pytest.raises(HTTPException) as exc:
        repos_route._assert_owner_visible("gitlab", "tok", "nope", {"username": "alice"})
    assert exc.value.status_code == 400
    detail = exc.value.detail
    assert isinstance(detail, dict)
    assert detail["error_code"] == "NAMESPACE_NOT_VISIBLE"

def test_gitlab_lister_uses_provider_spaces_port(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod
    import src.kernel.token_resolver as tr

    class _Prov:
        def list_create_spaces(self, token):
            return [{"path": "grp/sub", "name": "SUB", "kind": "group"}]

    monkeypatch.setattr(_vcs_mod, "create_provider", lambda p: _Prov())
    refs = ns_mod.list_org_namespaces("gitlab", "tok")
    assert [(r.path, r.kind) for r in refs] == [("grp/sub", KIND_ORG)]


def test_personal_owner_uses_platform_login_not_local_username(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod
    import src.kernel.token_resolver as tr

    class _Prov:
        def verify_token(self, token):
            return {"username": "account-a", "name": "Account A"}

        def list_create_spaces(self, token):
            return [{"path": "group-a", "name": "Group A", "kind": "group"}]

    monkeypatch.setattr(_vcs_mod, "create_provider", lambda p: _Prov())

    paths = ns_mod.namespace_paths("gitlab", "tok", {"login": "account-c"})
    assert paths == {"account-a", "group-a"}
    ns_mod.assert_owner_visible("gitlab", "tok", "account-a", {"login": "account-c"})
    ns_mod.assert_owner_visible("gitlab", "tok", "group-a", {"login": "account-c"})
    with pytest.raises(NamespaceNotVisible):
        ns_mod.assert_owner_visible("gitlab", "tok", "gitlab-org", {"login": "account-c"})
    with pytest.raises(NamespaceNotVisible):
        ns_mod.assert_owner_visible("gitlab", "tok", "account-c", {"login": "account-c"})


def test_platform_login_falls_back_when_provider_unavailable(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod
    import src.kernel.token_resolver as tr

    def _boom(p):
        raise RuntimeError("provider down")

    monkeypatch.setattr(_vcs_mod, "create_provider", _boom)
    assert ns_mod.platform_login("gitlab", "tok") == ""


def test_instance_cards_join_the_registry_by_dialect(monkeypatch):
    from src.domains.mgmt.user import namespaces as ns_mod
    import src.kernel.ports.vcs_cards as cards

    class _Card:
        def __init__(self, dialect):
            self.dialect = dialect

    monkeypatch.setattr(cards, "list_vcs_platforms",
                        lambda: ["gitcode", "github", "gitee", "gitlab", "gitlab-corp", "github-corp"], raising=False)
    monkeypatch.setattr(cards, "get_platform_card",
                        lambda p: _Card("gitlab") if p == "gitlab-corp" else (
                            _Card("github") if p == "github-corp" else None), raising=False)

    providers = ns_mod.listable_providers()
    assert "gitlab-corp" in providers, providers
    assert "github-corp" not in providers
    assert {"gitcode", "github", "gitlab", "gitee"} <= set(providers)

    inst = ns_mod._registry()["gitlab-corp"]
    assert isinstance(inst, ns_mod._CardSpacesLister) and inst.provider == "gitlab-corp"

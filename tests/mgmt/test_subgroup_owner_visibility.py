from __future__ import annotations

import pytest

from src.domains.mgmt.user import namespaces as ns


@pytest.fixture()
def no_orgs(monkeypatch):
    monkeypatch.setattr(ns, "namespace_paths", lambda *a, **k: {"group-a"}, raising=False)
    return monkeypatch


def _patch_resolve(monkeypatch, result):
    from src.domains.mgmt import vcs as vcs_mod

    class _P:
        def resolve_namespace(self, token, owner):
            return result

    monkeypatch.setattr(vcs_mod, "create_provider", lambda provider: _P())


def test_subgroup_passes_when_resolve_namespace_finds_it(no_orgs):
    _patch_resolve(no_orgs, {"id": 42, "path": "group-a/sub-a"})
    ns.assert_owner_visible("gitlab", "tok", "group-a/sub-a")


def test_subgroup_rejected_when_resolve_namespace_is_empty(no_orgs):
    _patch_resolve(no_orgs, None)
    with pytest.raises(ns.NamespaceNotVisible):
        ns.assert_owner_visible("gitlab", "tok", "group-a/sub-a")


def test_top_level_group_still_uses_the_list(no_orgs):
    _patch_resolve(no_orgs, {"id": 1})
    with pytest.raises(ns.NamespaceNotVisible):
        ns.assert_owner_visible("gitlab", "tok", "other-group")


def test_non_gitlab_provider_with_slash_is_not_whitelisted(no_orgs):
    _patch_resolve(no_orgs, {"id": 1})
    with pytest.raises(ns.NamespaceNotVisible):
        ns.assert_owner_visible("github", "tok", "owner/repo")


def test_empty_owner_is_personal_space(no_orgs):
    ns.assert_owner_visible("gitlab", "tok", "")

def test_self_hosted_provider_key_with_gitlab_dialect_is_allowed(no_orgs):
    from src.domains.mgmt import vcs as vcs_mod
    import src.domains.runtime.public as rt_public

    class _Card:
        dialect = "gitlab"

    class _P:
        def resolve_namespace(self, token, owner):
            return {"id": 7, "path": owner}

    monkeypatch_ok = no_orgs
    monkeypatch_ok.setattr(rt_public, "get_platform_card", lambda p: _Card(), raising=True)
    monkeypatch_ok.setattr(vcs_mod, "create_provider", lambda provider: _P())
    ns.assert_owner_visible("gitlab-corp", "tok", "group-a/sub-a")


def test_non_gitlab_dialect_self_hosted_is_still_rejected(no_orgs):
    import src.domains.runtime.public as rt_public
    from src.domains.mgmt import vcs as vcs_mod

    class _Card:
        dialect = "github"

    class _P:
        def resolve_namespace(self, token, owner):
            return {"id": 7}

    no_orgs.setattr(rt_public, "get_platform_card", lambda p: _Card(), raising=True)
    no_orgs.setattr(vcs_mod, "create_provider", lambda provider: _P())
    with pytest.raises(ns.NamespaceNotVisible):
        ns.assert_owner_visible("gitlab-corp", "tok", "group-a/sub-a")

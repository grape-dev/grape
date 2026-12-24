import pytest

from src.domains.mgmt.user.db import resolve_managed_repo_key


def test_provider_hint_resolves_target_platform_key():
    got = resolve_managed_repo_key("acme", "x", provider="github")
    assert got == "github:acme/x", got


def test_repo_key_hint_wins_verbatim():
    got = resolve_managed_repo_key("acme", "x", repo_key="gitee:acme/x")
    assert got == "gitee:acme/x", got


def test_two_platforms_do_not_collapse_to_one():
    gh = resolve_managed_repo_key("acme", "x", provider="github")
    gc = resolve_managed_repo_key("acme", "x", provider="gitcode")
    assert gh != gc
    assert gh == "github:acme/x" and gc == "gitcode:acme/x"


def test_owner_prefix_stripped_by_route_before_resolve():
    got = resolve_managed_repo_key("github", "x", provider="github")
    assert got == "github:github/x", got

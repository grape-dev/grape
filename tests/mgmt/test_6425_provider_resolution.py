"""Issue #6425：同名仓跨平台解析 —— provider/repo_key 线索直取目标键（不落候选集探针）。

平台条件整改要求：补绑/换 Token 路径带 provider 时不得因 `LIMIT 1` 落到另一平台行。
这里只覆盖纯函数分支（不触库），候选集探针分支（无 provider）保持历史语义，由既有用例覆盖。
"""
import pytest

from src.domains.mgmt.user.db import resolve_managed_repo_key


def test_provider_hint_resolves_target_platform_key():
    """给 provider 时直取该平台键，而不是默认 gitcode 前缀。"""
    got = resolve_managed_repo_key("acme", "x", provider="github")
    assert got == "github:acme/x", got


def test_repo_key_hint_wins_verbatim():
    """给 repo_key 时原样返回（写端点已做归属校验）。"""
    got = resolve_managed_repo_key("acme", "x", repo_key="gitee:acme/x")
    assert got == "gitee:acme/x", got


def test_two_platforms_do_not_collapse_to_one():
    """同名仓两个平台必须解析成两个不同键。"""
    gh = resolve_managed_repo_key("acme", "x", provider="github")
    gc = resolve_managed_repo_key("acme", "x", provider="gitcode")
    assert gh != gc
    assert gh == "github:acme/x" and gc == "gitcode:acme/x"


def test_owner_prefix_stripped_by_route_before_resolve():
    """端点侧会先剥 owner 前缀；此处保证带前缀 owner 仍能得到同一 repo 段。"""
    got = resolve_managed_repo_key("github", "x", provider="github")
    assert got == "github:github/x", got
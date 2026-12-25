"""Issue #5993：webhook 分派/鉴权形态单一来源守卫（防调用方再写平台分支）。"""
from __future__ import annotations


def test_webhook_family_registry_is_single_source():
    from src.domains.mgmt.user import repo_manager as rm

    families = rm._WEBHOOK_FUNC_FAMILIES
    assert set(families) == {"github_web", "gitee_v5", "gitlab_v4"}
    for entry in families.values():
        assert isinstance(entry, tuple) and len(entry) == 3
        assert all(callable(fn) for fn in entry)


def test_setup_kwargs_derive_from_dialect_not_provider_name():
    import pytest

    from src.domains.mgmt.user import repo_manager as rm

    gh = rm._setup_kwargs_fn("github_web")
    v5 = rm._setup_kwargs_fn("gitee_v5")
    assert gh("secret", "tok", True) == {"webhook_secret": "secret"}
    assert gh("secret", "tok", False) == {}
    assert v5("secret", "tok", True) == {"webhook_password": "secret"}
    # 2026-12-19（#5374 加固后 fail-closed）：v5 方言 hook password 只能是随机
    # 密钥，secret 为空一律 RuntimeError，绝不回落 wh_token（token 即密钥的第二入口）。
    with pytest.raises(RuntimeError, match="secret 为空"):
        v5("", "tok", False)
    with pytest.raises(RuntimeError, match="secret 为空"):
        v5("", "tok", True)

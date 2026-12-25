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
    with pytest.raises(RuntimeError, match="secret 为空"):
        v5("", "tok", False)
    with pytest.raises(RuntimeError, match="secret 为空"):
        v5("", "tok", True)

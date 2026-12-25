import json

import pytest

from src.kernel.session_manager import db, db_lock


@pytest.fixture(autouse=True)
def _env():
    with db_lock:
        db.cursor().execute("INSERT OR REPLACE INTO meta (key,value) VALUES "
                            "('global_bot_usernames','[\"gc-bot-a\",\"gc-bot-b\"]')")
        db.cursor().execute("DELETE FROM meta WHERE key='global_bot_gitee_username'")
        for t in ("managed_repos", "grape_t_repo_credentials"):
            db.cursor().execute(f"DELETE FROM {t} WHERE repo_key LIKE 'b1%' OR repo_key LIKE '%:b1o/b1r'")
        db.commit()
    from src.domains.mgmt.user.db import _invalidate_global_bot_cache
    _invalidate_global_bot_cache()
    yield
    with db_lock:
        db.cursor().execute("DELETE FROM meta WHERE key IN "
                            "('global_bot_usernames','global_bot_gitee_username')")
        for t in ("managed_repos", "grape_t_repo_credentials"):
            db.cursor().execute(f"DELETE FROM {t} WHERE repo_key LIKE 'b1%' OR repo_key LIKE '%:b1o/b1r'")
        db.commit()
    _invalidate_global_bot_cache()



def test_b1_registry_gitlab_pat_registered():
    from src.domains.mgmt.user.credential_registry import lookup, validate_fields
    spec = lookup("gitlab_pat")
    assert spec is not None and spec.scope == "user"
    ok, missing = validate_fields("gitlab_pat", {"token": "tok"})
    assert ok and not missing
    assert not validate_fields("gitlab_pat", {})[0]
    ospec = lookup("gitlab_oauth")
    assert ospec is not None and ospec.deprecated is True


def test_b1_registry_known_platforms_card_driven():
    from src.domains.mgmt.user.credential_registry import _known_platforms, _PAT_SPECS
    known = _known_platforms()
    for p in ("gitcode", "github", "gitee", "gitlab"):
        assert p in known, p
    pat_keys = {s.key for s in _PAT_SPECS}
    assert {"gitcode_pat", "github_pat", "gitee_pat", "gitlab_pat"} <= pat_keys


def test_b1_registry_dynamic_pat_fallback_covers_gitlab():
    from src.domains.mgmt.user.credential_registry import _is_dynamic_pat
    import src.domains.mgmt.user.credential_registry as cr
    orig = cr.get_platform_card if hasattr(cr, "get_platform_card") else None
    try:
        import builtins
        real_import = builtins.__import__

        def _boom(name, *a, **k):
            if "platform_card" in name:
                raise RuntimeError("card system down")
            return real_import(name, *a, **k)
        builtins.__import__ = _boom
        assert _is_dynamic_pat("gitlab_pat") is True
        assert _is_dynamic_pat("nosuch_pat") is False
    finally:
        builtins.__import__ = real_import



def test_b1_gitee_bot_username_source_single_value(monkeypatch):
    from src.domains.mgmt.user import db as udb

    monkeypatch.setattr(udb, "_platform_bot_row", lambda p: {"username": "gt-bot-x"})
    from src.domains.mgmt.user.repo_manager import resolve_bot_username
    assert resolve_bot_username("gitee") == "gt-bot-x"
    assert get_usernames_for_gitee() == ["gt-bot-x"]


def get_usernames_for_gitee():
    from src.domains.mgmt.user.db import get_global_bot_usernames_for
    return get_global_bot_usernames_for("gitee")


def test_b1_gitee_bot_username_unset_does_not_fall_back_to_gitcode_pool(monkeypatch):
    from src.domains.mgmt.user import db as udb

    monkeypatch.setattr(udb, "_platform_bot_row", lambda p: {})
    monkeypatch.setattr(udb, "_legacy_platform_bot_seed", lambda p, k: "")
    monkeypatch.setattr(udb, "_card_bot_username", lambda p: "")
    assert get_usernames_for_gitee() == []
    from src.domains.mgmt.user import repo_manager as _rm
    monkeypatch.setattr(_rm, "_card_bot_username", lambda p: "")
    assert _rm.resolve_bot_username("gitee") == ""



def test_b1_supported_providers_fallback_symmetric():
    from src.domains.mgmt.routes import repos as repos_mod
    from src.domains.runtime.vcs import platform_card as pc
    orig = pc.list_vcs_platforms

    def _boom():
        raise RuntimeError("card system down")
    try:
        import src.domains.runtime.vcs.platform_card
        prev = src.domains.runtime.vcs.platform_card.list_vcs_platforms
        src.domains.runtime.vcs.platform_card.list_vcs_platforms = _boom
        fb = repos_mod._supported_providers()
        main = set(prev()) | {"gitcode", "github"}
        assert {"gitcode", "github", "gitlab", "gitee"} <= fb
        assert main <= fb
    finally:
        import src.domains.runtime.vcs.platform_card
        src.domains.runtime.vcs.platform_card.list_vcs_platforms = prev



def _seed_webhook_row(repo_key: str, secret: str):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, "
            "full_name, webhook_id, webhook_secret) VALUES (?, 'b1o', 'b1r', 'b1o/b1r', 1, ?)",
            (repo_key, secret))
        db.commit()


def test_b1_webhook_token_provider_isolated():
    from src.domains.mgmt.user.db import get_webhook_token_by_repo
    _seed_webhook_row("github:b1o/b1r", "sec-gh")
    _seed_webhook_row("gitlab:b1o/b1r", "sec-gl")
    assert get_webhook_token_by_repo("b1o/b1r", provider="gitlab") == "sec-gl"
    assert get_webhook_token_by_repo("b1o/b1r", provider="github") == "sec-gh"
    assert get_webhook_token_by_repo("b1o/b1r", provider="gitee") == ""


def test_b1_webhook_secret_lookup_provider_scoped():
    from src.domains.mgmt.user.db import get_webhook_secret_by_repo_key_any
    _seed_webhook_row("github:b1o/b1r", "sec-gh")
    _seed_webhook_row("gitlab:b1o/b1r", "sec-gl")
    assert get_webhook_secret_by_repo_key_any("b1o/b1r", provider="gitlab") == "sec-gl"
    assert get_webhook_secret_by_repo_key_any("b1o/b1r", provider="github") == "sec-gh"
    assert get_webhook_secret_by_repo_key_any("b1o/b1r") in ("sec-gh", "sec-gl")


def test_b1_webhook_token_provider_scoped_rc_fallback():
    from src.domains.mgmt.user.db import add_managed_repo, get_webhook_token_by_repo
    add_managed_repo("gitee:b1o/b1r", "b1o", "b1r", webhook_id=1,
                     **{"gitee_webhook_token": "wt-rc-gitee"})
    assert get_webhook_token_by_repo("b1o/b1r", provider="gitee") == "wt-rc-gitee"
    assert get_webhook_token_by_repo("b1o/b1r", provider="github") == ""

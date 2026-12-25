from __future__ import annotations

import sys
import types
from pathlib import Path

import re

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.domains.runtime.vcs import clone_endpoint as ce

_CARDS = {
    "gitcode": {"host": "gitcode.com", "clone_auth": "x_access_token", "bot_username": ""},
    "github": {"host": "github.com", "clone_auth": "x_access_token", "bot_username": ""},
    "gitlab": {"host": "gitlab.com", "clone_auth": "oauth2", "bot_username": ""},
    "gitee": {"host": "gitee.com", "clone_auth": "basic_password", "bot_username": ""},
}


def _fake_card(provider: str, bot_username: str = ""):
    cfg = dict(_CARDS[provider])
    if bot_username:
        cfg["bot_username"] = bot_username
    return types.SimpleNamespace(**cfg)


@pytest.fixture(autouse=True)
def _reset_clone_identity():
    from src.domains.runtime.vcs import clone_identity as ci

    ci._cache.clear()
    ci._locks.clear()
    ci._calls = 0
    yield
    ci._cache.clear()
    ci._locks.clear()


@pytest.fixture()
def cards(monkeypatch):
    def _get(provider: str):
        if provider not in _CARDS:
            return None
        return _fake_card(provider)

    import src.domains.runtime.vcs.platform_card as pc

    monkeypatch.setattr(pc, "get_platform_card", _get)
    monkeypatch.setattr(ce, "_warned_providers", set())
    return _get


@pytest.mark.parametrize("repo_key,expected", [
    ("gitcode:foo/bar", "https://gitcode.com/foo/bar.git"),
    ("github:foo/bar", "https://github.com/foo/bar.git"),
    ("gitee:foo/bar", "https://gitee.com/foo/bar.git"),
    ("gitlab:foo/bar", "https://gitlab.com/foo/bar.git"),
    ("foo/bar", "https://gitcode.com/foo/bar.git"),
])
def test_clone_url_per_platform(cards, repo_key, expected):
    assert ce.clone_url(repo_key) == expected


def test_clone_username_x_access_token(cards):
    assert ce.clone_username("gitcode", "gitcode:foo/bar") == "x-access-token"
    assert ce.clone_username("github", "github:foo/bar") == "x-access-token"


def test_clone_username_oauth2(cards):
    assert ce.clone_username("gitlab", "gitlab:foo/bar") == "oauth2"


def test_clone_username_basic_password_is_token_derived(cards, monkeypatch):
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    assert ce.clone_username("gitee", "gitee:alice/repo", "tok") == "token-login"
    assert ce.clone_username("gitee", "gitee:some-org/repo", "tok") == "token-login"


def test_clone_username_ignores_card_bot_username(cards, monkeypatch):
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ce, "_card",
                        lambda p: _fake_card(p, bot_username="wrong-bot") if p == "gitee" else cards(p))
    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    assert ce.clone_username("gitee", "gitee:alice/repo", "tok") == "token-login"


def test_basic_password_without_token_raises(cards):
    with pytest.raises(ce.CloneUsernameUnresolved) as ei:
        ce.clone_username("gitee", "gitee:alice/repo")
    assert ei.value.code == "clone_username_unresolved"


def test_unknown_platform_raises_clone_endpoint_error(cards):
    with pytest.raises(ce.CloneEndpointError) as ei:
        ce.clone_url("unknownhost:foo/bar")
    assert ei.value.code == "platform_not_registered"


def test_repogit_keeps_platform_card_missing_error(cards):
    from src.domains.runtime.engine import repogit
    from src.domains.runtime.vcs.platform_card import PlatformCardMissingError

    with pytest.raises(PlatformCardMissingError):
        repogit.clone_url_for("unknownhost:foo/bar")
    assert repogit.clone_url_for("gitee:foo/bar") == "https://gitee.com/foo/bar.git"


def test_clone_params_shape_and_no_token(cards, monkeypatch):
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "foo")
    params = ce.clone_params("gitee:foo/bar", "tok")
    assert set(params) == {"provider", "owner", "repo", "clone_url", "clone_auth",
                           "username", "username_source"}
    assert params["username"] == "foo" and params["username_source"] == "token_derived"
    assert not any(k in params for k in ("token", "password", "secret"))


def test_git_credential_uses_same_derivation(cards, monkeypatch):
    from src.domains.mgmt.routes import repos as mrepos
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    orig = mrepos._repo_platform_token
    mrepos._repo_platform_token = lambda owner, repo, user, p, **kw: ("fake-token", "user")
    try:
        cred = mrepos.get_repo_git_credential("foo", "bar", user={"id": 0}, p="gitee")
    finally:
        mrepos._repo_platform_token = orig
    assert cred["clone_url"] == ce.clone_url("gitee:foo/bar")
    assert cred["username"] == "token-login"
    assert cred["username_source"] == "token_derived"


@pytest.mark.parametrize("rel", [
    "src/domains/runtime/agents/executor.py",
    "src/domains/runtime/agents/sandbox/sandbox_context.py",
    "src/domains/runtime/engine/takeover.py",
])
def test_no_hardcoded_gitcode_clone_url(rel):
    src = (ROOT / rel).read_text(encoding="utf-8")
    assert "https://gitcode.com/{_repo_name}" not in src
    assert "https://gitcode.com/{repo_short}" not in src
    assert "clone_endpoint" in src, f"{rel} 未接入 clone_endpoint 派生"


def test_sandbox_askpass_username_is_not_hardcoded_bot():
    src = (ROOT / "src/domains/runtime/agents/sandbox/backends/devbox.py").read_text(encoding="utf-8")
    assert 'Username*) echo "bot"' not in src
    assert "$GIT_BOT_USERNAME" in src
    assert "GIT_BOT_USERNAME" in src

def test_bot_token_env_name_per_platform(cards):
    assert ce.bot_token_env_name("gitcode:foo/bar") == "BOT_GITCODE_TOKEN"
    assert ce.bot_token_env_name("gitee:foo/bar") == "BOT_GITEE_TOKEN"
    assert ce.bot_token_env_name("github:foo/bar") == "BOT_GITHUB_TOKEN"
    assert ce.bot_token_env_name("gitlab:foo/bar") == "BOT_GITLAB_TOKEN"


def test_bot_token_from_env_prefers_derived_key_and_keeps_backcompat(cards):
    env = {"BOT_GITEE_TOKEN": "gitee-token", "BOT_GITCODE_TOKEN": "gitcode-token"}
    assert ce.bot_token_from_env(env, "gitee:foo/bar") == "gitee-token"
    assert ce.bot_token_from_env({"BOT_GITCODE_TOKEN": "gc"}, "gitee:foo/bar") == "gc"
    assert ce.bot_token_from_env({}, "gitee:foo/bar") == ""

def test_repogit_basic_auth_uses_derived_username(cards, monkeypatch):
    import base64 as _b64

    from src.domains.runtime.engine import repogit
    from src.domains.runtime.vcs import clone_identity as ci

    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "derived-login")

    hdr = repogit._basic_auth("tok", "basic_password", "gitee", repo_key="gitee:alice/repo")
    user = _b64.b64decode(hdr).decode().split(":", 1)[0]
    assert user == "derived-login"

    hdr2 = repogit._basic_auth("tok", "basic_password", "gitee", username="real-login")
    assert _b64.b64decode(hdr2).decode().split(":", 1)[0] == "real-login", \
        "调用方已派生好的用户名必须优先"


def test_repogit_basic_auth_raises_when_unresolvable(cards):
    import base64 as _b64

    from src.domains.runtime.engine import repogit

    with pytest.raises(ce.CloneUsernameUnresolved):
        repogit._basic_auth("tok", "basic_password", "gitee", repo_key="gitee:alice/repo")


def test_clone_username_source_is_observable(monkeypatch):
    from src.domains.runtime.vcs import clone_endpoint as ce
    from src.domains.runtime.vcs import clone_identity as ci

    card = type("C", (), {"host": "gitee.com", "clone_auth": "basic_password",
                          "bot_username": "acme", "token_env": ""})()
    orig = ce._card
    ce._card = lambda p: card
    monkeypatch.setattr(ci, "_fetch_login", lambda p, t: "token-login")
    try:
        user, src = ce.clone_username_source("gitee", "gitee:some-org/repo", "tok")
        assert user == "token-login" and src == "token_derived"

        card.clone_auth = "x_access_token"
        user, src = ce.clone_username_source("gitee", "gitee:o/r")
        assert user == "x-access-token" and src == "scheme_const"

        assert ce.clone_username("gitee", "gitee:o/r") == "x-access-token"
    finally:
        ce._card = orig


def test_f_legacy_gitcode_env_fallback_is_logged(monkeypatch, caplog):
    import logging

    from src.domains.runtime.vcs import clone_endpoint as ce

    ce._warned_legacy_env.discard("gitee:o/r")
    env = {"BOT_GITCODE_TOKEN": "legacy-token"}
    with caplog.at_level(logging.WARNING):
        v1 = ce.bot_token_from_env(env, "gitee:o/r")
        v2 = ce.bot_token_from_env(env, "gitee:o/r")
    assert v1 == v2 == "legacy-token", "回落值本身必须保留（升级期兼容）"
    hits = [r for r in caplog.records if "回落 BOT_GITCODE_TOKEN" in r.getMessage()]
    assert len(hits) == 1, f"应恰好一条告警（去重），实际 {len(hits)}"
    assert "gitee:o/r" in hits[0].getMessage()
    ce._warned_legacy_env.discard("gitee:o/r")

_KNOWN_CLONE_HOST_LITERALS = {
    "src/domains/runtime/vcs/repo_manager.py",
    "src/domains/runtime/agents/org_context_repo.py",
    "src/api/main.py",
    "src/api/server_common.py",
    "src/domains/runtime/agents/executor.py",
    "src/domains/runtime/pipeline/event_pipeline.py",
    "src/domains/runtime/storage/scene_sync.py",
    "src/kernel/repo.py",
    "src/kernel/worker_package.py",
}


def test_repo_wide_no_new_hardcoded_clone_hosts():
    root = ROOT / "src"
    host = re.compile(r"https://(?:gitcode|gitee|github)\.com/")
    offenders = set()
    for f in root.rglob("*.py"):
        rel = str(f.relative_to(ROOT))
        for line in f.read_text(encoding="utf-8").splitlines():
            if host.search(line) and ".git" in line:
                offenders.add(rel)
                break
    new = sorted(offenders - _KNOWN_CLONE_HOST_LITERALS - {"src/domains/runtime/vcs/clone_endpoint.py"})
    assert not new, f"新增自拼仓库地址（应走 clone_endpoint）：{new}"


def test_sandbox_clone_uses_the_prefixed_key_not_the_bare_name():
    from src.domains.runtime.agents.sandbox.sandbox_context import build_context

    ctx = build_context({"repo_key": "gitee:acme/widget",
                         "env_extra": {"REPO_KEY": "gitee:acme/widget",
                                       "REPO_FULL_NAME": "acme/widget"}})
    url = getattr(ctx, "repo_url", "") or (ctx.get("repo_url") if isinstance(ctx, dict) else "")
    assert url == "https://gitee.com/acme/widget.git"

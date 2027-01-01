"""跨平台能力位：Basic-PAT 鉴权 / 平台自定义验签头 / Basic 口令验签 / 建钩子报文形态。

背景：Gitea、Azure DevOps、Bitbucket 这类平台以前挂不进平台卡，不是差配置，而是差三个
能力位——令牌怎么塞进请求头、webhook 用什么头验签、建钩子发什么形态的 body。这组测试
钉死这三处，避免以后有人"顺手"把 GitHub 约定再写死回去。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.vcs.dialects import (  # noqa: E402
    GenericBackend, get_dialect, verify_basic_auth,
)
from src.domains.runtime.vcs.platform_card import (  # noqa: E402
    PlatformCardError, _CONFIGS_DIR, build_platform_card, builtin_cards_from_dir,
)

_BODY = b'{"ref":"refs/heads/main"}'
_SECRET = "s3cr3t"


def _hex(raw: bytes = _BODY, secret: str = _SECRET) -> str:
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def _backend(raw: dict) -> GenericBackend:
    card = build_platform_card(raw["provider"], raw)
    return GenericBackend(card, get_dialect(card.dialect))


def _raw(provider: str, **overrides) -> dict:
    base = {
        "name": provider.capitalize(),
        "dialect": "github",
        "host": "example.com",
        "webhook_path": f"/webhook/{provider}",
        "event_header": "X-Event",
        "api_base": "https://example.com/api/v1",
        "api_auth": "token_header",
    }
    base.update(overrides)
    base["provider"] = provider
    return base


# ── 平台卡：gitea.json 本身 ────────────────────────────────────────────────

def test_gitea_card_ships_with_the_repo():
    cards = builtin_cards_from_dir(_CONFIGS_DIR)
    assert "gitea" in cards, "configs/platforms/gitea.json 未加载（整卡被拒？看日志）"
    card = cards["gitea"]
    assert card.dialect == "github"
    assert card.api_auth == "token_header"
    assert card.webhook_verify == "hmac"
    # 这三项是 Gitea 与 GitHub 的全部差异，少一项就接不上
    assert card.webhook_sig_header.lower() == "x-gitea-signature"
    assert card.webhook_sig_prefix == ""
    assert card.webhook_create_form == "gitea"
    assert card.webhook_dialect == "github_web", "载荷是 GitHub 形状，复用 github_web 即可"


# ── 验签头 / 前缀 ─────────────────────────────────────────────────────────

def test_github_card_keeps_sha256_prefix():
    backend = _backend(_raw("github", host="github.com", api_base="https://api.github.com"))
    assert backend.verify({"X-Hub-Signature-256": "sha256=" + _hex()}, _BODY, _SECRET)[0]
    # 裸 hex 在 GitHub 约定下必须被拒（前缀是契约的一部分）
    assert not backend.verify({"X-Hub-Signature-256": _hex()}, _BODY, _SECRET)[0]


def test_custom_sig_header_defaults_to_naked_hex():
    backend = _backend(_raw("gitea", webhook_sig_header="X-Gitea-Signature",
                            webhook_sig_prefix=""))
    assert backend.verify({"X-Gitea-Signature": _hex()}, _BODY, _SECRET)[0]
    ok, reason = backend.verify({"X-Gitea-Signature": "deadbeef"}, _BODY, _SECRET)
    assert not ok and "mismatch" in reason
    ok, reason = backend.verify({}, _BODY, _SECRET)
    assert not ok and "missing" in reason


def test_swapped_header_without_prefix_declaration_is_naked_hex():
    """只写头名、不写前缀 = 裸 hex（换头名就是换平台，不跟着 GitHub 加 sha256=）。"""
    backend = _backend(_raw("stash", webhook_sig_header="X-Hub-Signature"))
    assert backend.verify({"X-Hub-Signature": _hex()}, _BODY, _SECRET)[0]
    assert not backend.verify({"X-Hub-Signature": "sha256=" + _hex()}, _BODY, _SECRET)[0]


def test_sig_fields_rejected_outside_hmac():
    with pytest.raises(PlatformCardError, match="只对 webhook_verify='hmac' 有意义"):
        build_platform_card("ado", _raw("ado", webhook_verify="basic_auth",
                                        webhook_sig_header="X-Sig"))


@pytest.mark.parametrize("bad", ["bad header", "X_Sig", "X-Sig!", "X-Sig\r\nX-Evil"])
def test_sig_header_must_be_header_name(bad):
    with pytest.raises(PlatformCardError, match="webhook_sig_header 非法"):
        build_platform_card("x", _raw("x", webhook_sig_header=bad))


def test_sig_header_is_trimmed_not_rejected():
    """配置里多打一个空格不算错——strip 之后再校验。"""
    card = build_platform_card("x", _raw("x", webhook_sig_header="  X-Sig  "))
    assert card.webhook_sig_header == "X-Sig"


@pytest.mark.parametrize("bad", ["sha256=" + "a" * 64, "SHA256=", " sha256="])
def test_sig_prefix_must_be_short_lowercase(bad):
    with pytest.raises(PlatformCardError, match="webhook_sig_prefix 非法"):
        build_platform_card("x", _raw("x", webhook_sig_header="X-Sig",
                                      webhook_sig_prefix=bad))


# ── Basic 口令验签（ADO Service Hooks 形态）────────────────────────────────

def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_basic_auth_header_accepted_with_any_username():
    backend = _backend(_raw("ado", webhook_verify="basic_auth", api_auth="basic_pat"))
    ok, reason = backend.verify({"Authorization": _basic("anything", _SECRET)}, _BODY, _SECRET)
    assert ok, reason


def test_basic_auth_rejects_wrong_or_absent_password():
    ok, reason = verify_basic_auth({"Authorization": _basic("u", "nope")}, _SECRET)
    assert not ok and "mismatch" in reason
    ok, reason = verify_basic_auth({}, _SECRET)
    assert not ok and "missing" in reason
    ok, reason = verify_basic_auth({"Authorization": "Bearer tok"}, _SECRET)
    assert not ok and "missing" in reason
    ok, reason = verify_basic_auth({"Authorization": "Basic !!!not-base64"}, _SECRET)
    assert not ok and "mismatch" in reason
    # 缺冒号：不是一个合法 Basic 凭据
    ok, reason = verify_basic_auth(
        {"Authorization": "Basic " + base64.b64encode(b"nocolon").decode()}, _SECRET)
    assert not ok and "mismatch" in reason


def test_basic_auth_never_accepts_empty_secret():
    """没配口令 ≠ 任何口令都对。fail-closed 是本仓的取向。"""
    ok, _ = verify_basic_auth({"Authorization": _basic("u", "")}, "")
    assert not ok
    ok, _ = verify_basic_auth({"Authorization": _basic("u", "anything")}, "")
    assert not ok


def test_plain_token_compare_still_works():
    """token_compare 平台（GitLab/Gitee）不受新分支影响。"""
    backend = _backend(_raw("gitlab", dialect="gitlab", api_auth="private_token",
                            webhook_verify="token_compare"))
    assert backend.verify({"X-Gitlab-Token": _SECRET}, _BODY, _SECRET)[0]
    assert not backend.verify({"X-Gitlab-Token": "nope"}, _BODY, _SECRET)[0]


# ── api_auth=basic_pat ────────────────────────────────────────────────────

def test_basic_pat_builds_blank_username_header(monkeypatch):
    import urllib.request

    from src.domains.mgmt.vcs.base import GenericVcsProvider
    import src.kernel.upstream_http as upstream_http

    card = build_platform_card("ado", _raw("ado", api_auth="basic_pat",
                                           api_base="https://dev.azure.com"))
    provider = GenericVcsProvider(card)
    seen = {}

    class _FakeResp:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    real_request = urllib.request.Request

    def _spy(url, data=None, method=None, headers=None):
        seen["headers"] = dict(headers or {})
        return real_request(url, data=data, method=method, headers=headers)

    monkeypatch.setattr(urllib.request, "Request", _spy)
    monkeypatch.setattr(upstream_http, "open_with_policy", lambda req, **kw: _FakeResp())

    provider._http_with_headers("GET", "/_apis/projects", "pat-token")

    auth = seen["headers"].get("Authorization", "")
    assert auth.startswith("Basic ")
    decoded = base64.b64decode(auth[len("Basic "):]).decode()
    assert decoded == ":pat-token", "Basic-PAT 的用户名位必须留空（否则上游按账号密码解析）"


def test_create_repo_sends_real_booleans_on_json_platforms():
    """Gitea/GitLab 这类 JSON 平台收到字符串 "true" 会直接 422。"""
    from src.domains.mgmt.vcs.base import GenericVcsProvider

    card = build_platform_card("gitea", _raw("gitea", api_auth="token_header"))
    provider = GenericVcsProvider(card)
    captured = {}

    def _fake(method, path, token, data=None, form=False):
        captured.update({"data": data, "form": form})
        return {"id": 1}

    provider._http = _fake  # type: ignore[assignment]
    provider.create_repo("t", "demo", private=True, auto_init=True, default_branch="main")
    assert captured["data"]["private"] is True
    assert captured["data"]["auto_init"] is True

    # 表单形态（GitCode/Gitee）必须仍发 "true"/"false" 字符串
    form_card = build_platform_card("gitcode", {
        "name": "GitCode", "dialect": "github", "host": "gitcode.com",
        "webhook_path": "/webhook/gitcode", "event_header": "X-GitCode-Event",
        "api_base": "https://api.gitcode.com/api/v5", "api_auth": "query_token"})
    form_provider = GenericVcsProvider(form_card)
    form_provider._http = _fake  # type: ignore[assignment]
    form_provider.create_repo("t", "demo", private=True, auto_init=True)
    assert captured["data"]["private"] == "true"
    assert captured["data"]["auto_init"] == "true"


# ── 建钩子报文形态 ────────────────────────────────────────────────────────

def test_setup_github_webhook_emits_gitea_body():
    from src.domains.mgmt.user import repo_manager as rm

    seen = {}

    def _fake_req(method, url, token="", body=None, _resolve_rename=True):
        seen.update({"method": method, "url": url, "body": body})
        return {"id": 42}

    orig = rm._github_req
    rm._github_req = _fake_req
    try:
        hook_id = rm.setup_github_webhook(
            "tok", "acme", "widget", "https://g/hook", "secret-value",
            api_base="https://gitea.example.com/api/v1", provider="gitea",
            body_form="gitea")
    finally:
        rm._github_req = orig

    assert hook_id == 42
    assert seen["url"] == "https://gitea.example.com/api/v1/repos/acme/widget/hooks"
    body = seen["body"]
    assert body["type"] == "gitea", "Gitea 缺 type 会整条 422"
    assert "name" not in body
    assert body["config"]["secret"] == "secret-value"
    assert body["config"]["url"] == "https://g/hook"


def test_setup_github_webhook_keeps_github_body_by_default():
    from src.domains.mgmt.user import repo_manager as rm

    seen = {}
    orig = rm._github_req
    rm._github_req = lambda m, u, t="", body=None, _resolve_rename=True: (
        seen.update({"body": body}) or {"id": 7})
    try:
        rm.setup_github_webhook("tok", "o", "r", "https://g/hook", "s")
    finally:
        rm._github_req = orig
    assert seen["body"]["name"] == "web"
    assert "type" not in seen["body"]


def test_generated_secret_is_persisted_under_the_right_provider_key():
    """老代码把 repo_key 写死成 github:…，Gitea 的钩子密钥会存到别人的行上。"""
    from src.domains.mgmt.user import db as mgmt_db
    from src.domains.mgmt.user import repo_manager as rm

    stored = {}
    orig_req = rm._github_req
    orig_set = mgmt_db.set_managed_repo_webhook_secret
    rm._github_req = lambda m, u, t="", body=None, _resolve_rename=True: {"id": 9}
    mgmt_db.set_managed_repo_webhook_secret = (
        lambda repo_key, secret: stored.update({"repo_key": repo_key, "secret": secret}) or True)
    try:
        rm.setup_github_webhook("tok", "acme", "widget", "https://g/hook", "",
                                api_base="https://gitea.example.com/api/v1",
                                provider="gitea", body_form="gitea")
    finally:
        rm._github_req = orig_req
        mgmt_db.set_managed_repo_webhook_secret = orig_set

    assert stored["repo_key"] == "gitea:acme/widget"
    assert stored["secret"], "空密钥时必须自动生成并落库（否则验签永远 mismatch）"


def test_webhook_dialect_dispatch_passes_body_form_only_for_github_web(monkeypatch):
    from src.domains.mgmt.user import repo_manager as rm
    from src.domains.runtime.public import get_platform_card

    card = get_platform_card("gitea")
    assert card is not None, "运行时装不到 gitea 卡（平台卡装配未生效）"
    cfg = rm.get_hosting_provider_config("gitea")
    assert cfg["webhook_dialect"] == "github_web"
    assert cfg["setup_webhook"].keywords.get("body_form") == "gitea"
    assert cfg["setup_webhook"].keywords.get("provider") == "gitea"
    # find/remove 的签名没有这两个参数，不能顺手塞进去（会 TypeError）
    assert "body_form" not in (cfg["find_webhook"].keywords or {})
    assert "body_form" not in (cfg["remove_webhook"].keywords or {})


# ── 表驱动部署：扩展位回落到文件卡 ────────────────────────────────────────

def test_card_extension_fields_are_derived_from_file_card():
    from src.domains.runtime.vcs.card_sources import _CARD_EXTENSION_FIELDS

    for key in ("webhook_sig_header", "webhook_sig_prefix", "webhook_create_form"):
        assert key in _CARD_EXTENSION_FIELDS, (
            f"{key} 是文件卡专有位：表驱动的部署里没有这列，必须回落文件卡声明，"
            "否则升级后 Gitea 的验签头/建钩子形态会静默丢成 GitHub 默认")

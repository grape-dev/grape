import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import inspect
from types import SimpleNamespace

import pytest

from src.domains.mgmt.user import repo_manager as rm



def _batch_a_landed(feature: str) -> bool:
    if feature == "host":
        return 'or "gitcode.com"' not in inspect.getsource(rm._host_of_url)
    if feature == "bot_username":
        return 'GLOBAL_BOT_USERNAME_SOURCES["gitcode"]' not in inspect.getsource(
            rm.resolve_bot_username)
    if feature == "template_source":
        return '"source_platform", "gitcode"' not in inspect.getsource(
            rm.push_template_to_repo)
    raise ValueError(feature)



class _FakeVCSHTTP:

    def __init__(self):
        self.calls: list[tuple] = []
        self.script: dict[str, object] = {}

    def req(self, method, url, token="", body=None):
        self.calls.append((method, url, token, body))
        resp = self.script.get(url)
        if isinstance(resp, Exception):
            raise resp
        return {} if resp is None else resp

    def req_query(self, method, path, token, params=None, base=None):
        url = f"{base or rm.API_BASE}{path}"
        self.calls.append((method, url, token, params))
        resp = self.script.get(url)
        if isinstance(resp, Exception):
            raise resp
        return {} if resp is None else resp


@pytest.fixture()
def mock_vcs_http(monkeypatch):
    fake = _FakeVCSHTTP()
    monkeypatch.setattr(rm, "_req", fake.req)
    monkeypatch.setattr(rm, "_req_query", fake.req_query)
    return fake


@pytest.fixture()
def fake_bot_sources(monkeypatch):
    import src.domains.mgmt.user.db as user_db
    sources = {"gitcode": "gc-bot", "github": "gh-bot"}
    monkeypatch.setattr(user_db, "_platform_bot_username", lambda p: sources.get(p, ""))
    return sources


@pytest.fixture()
def no_card(monkeypatch):
    import src.domains.runtime.vcs.platform_card as pc
    monkeypatch.setattr(pc, "get_platform_card", lambda p: None)
    return pc



@pytest.mark.skipif(not _batch_a_landed("host"),
                    reason="批次 A 未落盘：_host_of_url 仍有 gitcode.com 回退（落盘后本锁自动激活）")
@pytest.mark.skipif(not _batch_a_landed("host"),
                    reason="批次 A 未落盘：_host_of_url 仍有 gitcode.com 回退（落盘后本锁自动激活）")
def test_unknown_url_host_fail_closed():
    assert rm._host_of_url("::::not-a-url::::") == ""
    assert rm._host_of_url("") == ""


@pytest.mark.skipif(not _batch_a_landed("bot_username"),
                    reason="批次 A 未落盘：resolve_bot_username 仍有 gitcode pool 兜底")
@pytest.mark.skipif(not _batch_a_landed("bot_username"),
                    reason="批次 A 未落盘：resolve_bot_username 仍有 gitcode pool 兜底")
def test_unknown_platform_bot_username_fail_closed(fake_bot_sources, monkeypatch):
    monkeypatch.setattr(rm, "_KNOWN_VCS_PROVIDERS", lambda: {"gitcode", "github", "gitlab"})
    monkeypatch.setattr(rm, "_card_bot_username", lambda p: "")
    with pytest.raises(ValueError) as ei:
        rm.resolve_bot_username("nosuchplatform")
    assert "nosuchplatform" in str(ei.value)


@pytest.mark.skipif(not _batch_a_landed("template_source"),
                    reason="批次 A 未落盘：source_platform 仍缺省 gitcode")
@pytest.mark.skipif(not _batch_a_landed("template_source"),
                    reason="批次 A 未落盘：source_platform 仍缺省 gitcode")
def test_unknown_template_source_platform_fail_closed(monkeypatch):
    monkeypatch.setattr(rm, "_run_git", lambda args, cwd, timeout=120: "")
    template = {"source": "git", "source_repo": "own/repo",
                "source_platform": "nosuchplatform"}
    with pytest.raises(ValueError) as ei:
        rm.push_template_to_repo(template, "owner", "target", "tok")
    assert "nosuchplatform" in str(ei.value)



def test_github_webhook_dispatch_via_provider_config(mock_vcs_http, fake_bot_sources):
    import src.domains.mgmt.user.db as user_db
    import src.domains.runtime.vcs.platform_card as pc
    import src.kernel.config

    monkey_targets = [
        (user_db, "get_global_bot_token_for", lambda p: f"bot-{p}-tok"),
        (pc, "get_platform_card",
         lambda p: SimpleNamespace(host="github.com", webhook_path="/webhook/github",
                                   bot_username="gh-bot", dialect="github",
                                   webhook_dialect="github_web",
                                   api_base="https://api.github.com",
                                   token_storage_field="bot_github_token",
                                   webhook_token_field="github_webhook_token")),
    ]
    saved = [(m, n, getattr(m, n)) for m, n, _ in monkey_targets]
    try:
        for m, n, v in monkey_targets:
            setattr(m, n, v)
        cfg = rm.get_hosting_provider_config("github")
    finally:
        for m, n, v in saved:
            setattr(m, n, v)

    assert cfg["setup_webhook"].func is rm.setup_github_webhook
    assert cfg["find_webhook"].func is rm.find_existing_github_webhook
    assert cfg["remove_webhook"].func is rm.remove_github_webhook
    assert cfg["find_webhook"].keywords == {"api_base": "https://api.github.com"}
    # setup 比 find/remove 多带两份上下文：provider（自动生成密钥回滚时的 repo_key 前缀）
    # 与 body_form（建钩子报文形态，Gitea 用 type 而非 name）。
    assert cfg["setup_webhook"].keywords == {"api_base": "https://api.github.com",
                                            "provider": "github",
                                            "body_form": "github"}
    assert cfg["webhook_url_suffix"] == "/webhook/github"
    assert cfg["db_token_field"] == "github_webhook_token"
    assert cfg["bot_username"] == "gh-bot"

    monkey_src = rm._github_req
    try:
        rm._github_req = mock_vcs_http.req
        mock_vcs_http.script["https://api.github.com/repos/own/repo/hooks"] = [
            {"id": 1, "config": {"url": "https://other/hook"}}]
        assert cfg["find_webhook"]("gh-tok", "own", "repo", "https://x/hook") is None
    finally:
        rm._github_req = monkey_src
    assert mock_vcs_http.calls, "github webhook 查找应发出 API 请求"
    method, url, token, _body = mock_vcs_http.calls[0]
    assert method == "GET" and url == "https://api.github.com/repos/own/repo/hooks"
    assert token == "gh-tok"



def test_new_platform_reuses_webhook_family_via_card(mock_vcs_http, fake_bot_sources):
    import src.domains.mgmt.user.db as user_db
    import src.domains.runtime.vcs.platform_card as pc

    monkey_targets = [
        (user_db, "get_global_bot_token_for", lambda p: f"bot-{p}-tok"),
        (rm, "resolve_bot_username", lambda p: "gitea-bot"),
        (pc, "get_platform_card",
         lambda p: SimpleNamespace(host="gitea.example.com", webhook_path="/webhook/gitea",
                                   bot_username="gitea-bot", dialect="github",
                                   webhook_dialect="github_web",
                                   api_base="https://gitea.example.com/api/v1",
                                   token_storage_field="",
                                   webhook_token_field="")),
    ]
    saved = [(m, n, getattr(m, n)) for m, n, _ in monkey_targets]
    try:
        for m, n, v in monkey_targets:
            setattr(m, n, v)
        cfg = rm.get_hosting_provider_config("gitea")
    finally:
        for m, n, v in saved:
            setattr(m, n, v)

    assert cfg["find_webhook"].func is rm.find_existing_github_webhook
    assert cfg["find_webhook"].keywords == {"api_base": "https://gitea.example.com/api/v1"}
    assert cfg["webhook_url_suffix"] == "/webhook/gitea"

    monkey_src = rm._github_req
    try:
        rm._github_req = mock_vcs_http.req
        mock_vcs_http.script[
            "https://gitea.example.com/api/v1/repos/own/repo/hooks"] = [
            {"id": 1, "config": {"url": "https://other/hook"}}]
        assert cfg["find_webhook"]("gitea-tok", "own", "repo", "https://x/hook") is None
    finally:
        rm._github_req = monkey_src
    assert mock_vcs_http.calls, "gitea webhook 查找应发出 API 请求"
    method, url, token, _body = mock_vcs_http.calls[-1]
    assert method == "GET" and url == "https://gitea.example.com/api/v1/repos/own/repo/hooks"
    assert token == "gitea-tok"



def test_webhook_dialect_undeclared_fail_closed(monkeypatch):
    import src.domains.runtime.vcs.platform_card as pc
    monkeypatch.setattr(pc, "get_platform_card",
                        lambda p: SimpleNamespace(host="x.example.com", dialect="gitlab",
                                                  webhook_dialect="", api_base="https://x/api"))
    with pytest.raises(ValueError) as ei:
        rm.get_hosting_provider_config("xplatform")
    assert "xplatform" in str(ei.value) and "webhook_dialect" in str(ei.value)



def test_card_driven_target_host_on_template_push(tmp_path, monkeypatch):
    import src.kernel.config

    tmpl_dir = tmp_path / "tmpl_cardhost"
    tmpl_dir.mkdir()
    (tmpl_dir / "README.md").write_text("hi", encoding="utf-8")
    (tmpl_dir / ".git").mkdir()
    monkeypatch.setattr(src.kernel.config, "EXAMPLE_DIR", str(tmp_path))

    git_calls: list[list[str]] = []
    monkeypatch.setattr(rm, "_run_git",
                        lambda args, cwd, timeout=120: git_calls.append(args) or "")

    import src.domains.runtime.vcs.platform_card as pc
    monkeypatch.setattr(pc, "get_platform_card",
                        lambda p: SimpleNamespace(host="vcs.example.com"))

    ok = rm.push_template_to_repo({"source": "local", "id": "tmpl_cardhost"},
                                  "owner", "target", "user-tok", provider="acme")
    assert isinstance(ok, dict) and ok.get("ok") is True and ok.get("pushed_to") == "main"
    remote = [a for a in git_calls if a[:2] == ["remote", "add"]]
    assert remote, "应设置 push remote"
    push_url = remote[0][3]
    assert push_url.endswith("vcs.example.com/owner/target.git"), push_url
    email = [a for a in git_calls if a[:2] == ["config", "user.email"]]
    assert email and email[0][2].endswith("@vcs.example.com"), email

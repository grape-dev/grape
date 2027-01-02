"""Azure DevOps 方言：平台卡 → 路径 / clone URL / 鉴权 / Service Hooks / 载荷解析。

ADO 与 GitHub 族不是"配置差异"而是"方言差异"：路径多一层 org/project、鉴权是
Basic+PAT、webhook 是 Service Hooks 订阅（不签名、只带回 Basic 口令）、载荷信封完全
不同（eventType + resource）。这组测试把五处差异逐条钉死。
"""
from __future__ import annotations

import base64
import inspect
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.domains.runtime.vcs.dialects import (  # noqa: E402
    AzureDevOpsDialect, GenericBackend, get_dialect,
)
from src.domains.runtime.vcs.platform_card import (  # noqa: E402
    PlatformCardError, _CONFIGS_DIR, build_platform_card, builtin_cards_from_dir,
)

_SECRET = "hook-secret"


def _card(**overrides):
    raw = {
        "name": "Azure DevOps",
        "dialect": "azuredevops",
        "host": "dev.azure.com",
        "webhook_path": "/webhook/azuredevops",
        "api_base": "https://dev.azure.com/acme",
        "api_auth": "basic_pat",
        "webhook_verify": "basic_auth",
        "webhook_dialect": "azure_devops",
        "webhook_create_form": "azure_devops_service_hooks",
        "clone_auth": "basic_password",
        "clone_url_template": "{scheme}://{host}{api_path}/{owner}/_git/{repo}",
        "pr_web_path": "pullrequests",
    }
    raw.update(overrides)
    return build_platform_card(str(raw.get("provider") or "azuredevops"), raw)


# ── 平台卡 ────────────────────────────────────────────────────────────────

def test_azuredevops_card_ships_with_the_repo():
    cards = builtin_cards_from_dir(_CONFIGS_DIR)
    assert "azuredevops" in cards, "configs/platforms/azuredevops.json 未加载（整卡被拒？看日志）"
    card = cards["azuredevops"]
    assert card.dialect == "azuredevops"
    assert card.api_auth == "basic_pat", "ADO 的 PAT 只能走 HTTP Basic"
    assert card.webhook_verify == "basic_auth", "Service Hooks 不签名，只带回 Basic 口令"
    assert card.webhook_dialect == "azure_devops"
    assert card.webhook_create_form == "azure_devops_service_hooks"
    assert card.clone_auth == "basic_password"
    assert card.clone_url_template.endswith("/_git/{repo}")


def test_card_rejects_unknown_clone_template_placeholder():
    with pytest.raises(PlatformCardError, match="未知占位符"):
        _card(clone_url_template="{scheme}://{host}/{org}/{owner}/{repo}")


def test_card_rejects_template_without_repo_placeholder():
    with pytest.raises(PlatformCardError, match="必须含"):
        _card(clone_url_template="{scheme}://{host}/{owner}")


def test_owner_is_namespace_defaults_from_dialect_and_can_be_declared():
    # GitLab 子组是历史行为：不声明也保持 True（否则 grp/sub/repo 会被切成两段）
    gitlab = build_platform_card("gitlab", {
        "name": "GitLab", "dialect": "gitlab", "host": "gitlab.com",
        "webhook_path": "/webhook/gitlab", "api_base": "https://gitlab.com/api/v4",
        "api_auth": "private_token"})
    assert gitlab.owner_is_namespace is True
    assert _card().owner_is_namespace is False, "ADO 的 owner 是 project，单段"
    assert _card(owner_is_namespace=True).owner_is_namespace is True


# ── clone URL 形状 ────────────────────────────────────────────────────────

def test_clone_url_uses_card_template(monkeypatch):
    from src.domains.runtime.vcs import clone_endpoint as ce

    monkeypatch.setattr(ce, "_card", lambda _p: _card())
    assert ce.clone_url("azuredevops:proj/repo") == \
        "https://dev.azure.com/acme/proj/_git/repo"


def test_clone_url_without_template_keeps_github_shape(monkeypatch):
    from src.domains.runtime.vcs import clone_endpoint as ce

    card = build_platform_card("gitea", {
        "name": "Gitea", "dialect": "github", "host": "gitea.example.com",
        "webhook_path": "/webhook/gitea", "api_base": "https://gitea.example.com/api/v1",
        "api_auth": "token_header"})
    monkeypatch.setattr(ce, "_card", lambda _p: card)
    assert ce.clone_url("gitea:acme/widget") == "https://gitea.example.com/acme/widget.git"


# ── 载荷解析 ──────────────────────────────────────────────────────────────

def _norm(event_type: str, resource: dict) -> dict:
    payload = {"eventType": event_type, "publisherId": "tfs", "resource": resource}
    return AzureDevOpsDialect().normalize(payload, "", "azuredevops")


def _repo(**extra):
    out = {"name": "widget", "project": {"id": "p-1", "name": "infra"}}
    out.update(extra)
    return out


def test_push_event_maps_to_push():
    out = _norm("git.push", {"repository": _repo(),
                             "refUpdates": [{"name": "refs/heads/main"}],
                             "pushedBy": {"uniqueName": "dev@corp.example"}})
    assert out["type"] == "push"
    assert out["repository"] == "infra/widget"
    assert out["branch"] == "main"
    assert out["actor"] == "dev@corp.example"


def test_tag_push_maps_to_tag_created():
    out = _norm("git.push", {"repository": _repo(),
                             "refUpdates": [{"name": "refs/tags/v1.0.0"}]})
    assert out["type"] == "tag_created"


@pytest.mark.parametrize("status,expected", [
    ("active", "pull_request_updated"),
    ("completed", "pull_request_merged"),
    ("abandoned", "pull_request_closed"),
])
def test_pullrequest_updated_follows_status(status, expected):
    out = _norm("git.pullrequest.updated", {
        "repository": _repo(),
        "pullRequest": {"pullRequestId": 7, "title": "feat: x", "status": status,
                        "sourceRefName": "refs/heads/feature/x",
                        "createdBy": {"uniqueName": "dev@corp.example"}},
    })
    assert out["type"] == expected
    assert out["branch"] == "feature/x"
    assert out["title"] == "feat: x"


def test_pr_created_and_comment_and_workitem():
    assert _norm("git.pullrequest.created", {"repository": _repo(),
                                             "pullRequest": {"title": "a"}})["type"] \
        == "pull_request_opened"
    assert _norm("ms.vss-code.git.pullrequestcomment.created", {
        "repository": _repo(),
        "pullRequest": {"pullRequestId": 3},
        "comment": {"id": 11, "author": {"uniqueName": "rev@corp.example"}}})["type"] \
        == "note_hook_pr"
    assert _norm("workitem.created", {"fields": {}})["type"] == "issue_opened"


def test_unknown_event_type_passes_through_instead_of_lying():
    assert _norm("build.complete", {})["type"] == "build.complete"


# ── 验签：basic_auth 走 GenericBackend，方言本身 fail-closed ──────────────

def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_generic_backend_verifies_basic_auth_for_ado():
    card = _card()
    backend = GenericBackend(card, get_dialect(card.dialect))
    assert backend.verify({"Authorization": _basic("ado", _SECRET)}, b"{}", _SECRET)[0]
    assert not backend.verify({"Authorization": _basic("ado", "nope")}, b"{}", _SECRET)[0]
    assert not backend.verify({}, b"{}", _SECRET)[0]


def test_ado_dialect_refuses_to_pretend_it_can_hmac():
    ok, reason = AzureDevOpsDialect().verify({}, b"{}", _SECRET)
    assert not ok and "unsupported" in reason


# ── Provider：仓库列表 / 建仓 / Service Hooks ─────────────────────────────

def _provider():
    from src.domains.mgmt.vcs.azuredevops import AzureDevOpsProvider

    return AzureDevOpsProvider(_card())


def test_repo_path_is_project_scoped():
    p = _provider()
    assert p._org == "acme"
    assert p._repo_path("infra", "my repo") == \
        "/infra/_apis/git/repositories/my%20repo?api-version=7.1"


def test_fetch_repos_maps_project_and_repo():
    p = _provider()
    p._http = lambda *a, **k: {"count": 2, "value": [
        {"id": "r1", "name": "widget", "project": {"name": "infra"},
         "webUrl": "https://dev.azure.com/acme/infra/_git/widget"},
        {"id": "r2", "name": "nocase", "project": {}},  # 没 project 的行直接跳过
    ]}
    rows = p.fetch_repos_with_role("pat")
    assert len(rows) == 1
    assert rows[0]["full_name"] == "infra/widget"
    assert rows[0]["owner"] == "infra"
    assert rows[0]["repo_id"] == "r1"
    assert rows[0]["is_admin"] is True


def test_create_repo_requires_project_and_normalizes():
    p = _provider()
    seen = {}

    def _http(method, path, token, data=None, form=False):
        seen.update({"method": method, "path": path, "data": data})
        return {"id": "r9", "name": "widget", "project": {"name": "infra"},
                "webUrl": "https://dev.azure.com/acme/infra/_git/widget"}

    p._http = _http
    assert p.create_repo("pat", "widget") == {"error": "Azure DevOps 建仓必须指定项目（owner=项目名）"}
    out = p.create_repo("pat", "widget", owner="infra")
    assert seen["path"].startswith("/infra/_apis/git/repositories")
    assert out["full_name"] == "infra/widget"


def test_setup_webhook_creates_one_subscription_per_event_with_basic_auth():
    p = _provider()
    calls = []

    def _http(method, path, token, data=None, form=False):
        if method == "GET":
            return {"id": "repo-guid"}
        calls.append(data)
        return {"id": 100 + len(calls)}

    p._http = _http
    hook_id = p.setup_webhook("pat", "infra", "widget", "https://grape.example.com/webhook/azuredevops",
                              _SECRET)
    assert hook_id == 104, "四个事件类型 → 四条订阅，返回最后一条 id 供回滚"
    assert len(calls) == 4
    first = calls[0]
    assert first["publisherId"] == "tfs"
    assert first["consumerId"] == "webHooks"
    assert first["publisherInputs"]["repository"] == "repo-guid"
    assert first["consumerInputs"]["url"].endswith("/webhook/azuredevops")
    assert first["consumerInputs"]["basicAuthPassword"] == _SECRET
    assert first["consumerInputs"]["basicAuthUsername"], "ADO 要求用户名栏非空"


def test_setup_webhook_rolls_back_created_subscriptions_on_failure():
    p = _provider()
    removed = []
    state = {"n": 0}

    def _http(method, path, token, data=None, form=False):
        if method == "GET":
            return {"id": "repo-guid"}
        if method == "DELETE":
            removed.append(path)
            return {}
        state["n"] += 1
        if state["n"] == 3:
            raise RuntimeError("boom")
        return {"id": state["n"]}

    p._http = _http
    with pytest.raises(RuntimeError):
        p.setup_webhook("pat", "infra", "widget", "https://g/hook", _SECRET)
    assert len(removed) == 2, "已建的订阅必须回滚，否则上游留下半个钩子"


def test_find_existing_webhook_matches_url_and_repository():
    p = _provider()

    def _http(method, path, token, data=None, form=False):
        if "/hooks/subscriptions" in path:
            return {"count": 2, "value": [
                {"id": 1, "consumerInputs": {"url": "https://other/hook"},
                 "publisherInputs": {"repository": "repo-guid"}},
                {"id": 2, "consumerInputs": {"url": "https://g/hook"},
                 "publisherInputs": {"repository": "repo-guid"}},
            ]}
        return {"id": "repo-guid"}

    p._http = _http
    assert p.find_existing_webhook("pat", "infra", "widget", "https://g/hook") == 2
    assert p.find_existing_webhook("pat", "infra", "widget", "") is None


def test_remove_webhook_targets_subscription_id():
    p = _provider()
    seen = {}
    p._http = lambda method, path, token, data=None, form=False: seen.update(
        {"method": method, "path": path}) or {}
    assert p.remove_webhook("pat", "infra", "widget", 42)
    assert seen["method"] == "DELETE"
    assert "/_apis/hooks/subscriptions/42" in seen["path"]


def test_collaborators_are_explicitly_unsupported():
    p = _provider()
    assert p.list_collaborators("pat", "infra", "widget") == []
    assert p.get_collaborator_permission("pat", "infra", "widget", "u") is None
    assert p.add_collaborator("pat", "infra", "widget", "u") is False
    assert p.remove_collaborator("pat", "infra", "widget", "u") is False


# ── 建钩子家族注册 ────────────────────────────────────────────────────────

def test_azure_devops_webhook_family_registered():
    from src.domains.mgmt.user import repo_manager as rm

    fam = rm._WEBHOOK_FUNC_FAMILIES["azure_devops"]
    assert [f.__name__ for f in fam] == [
        "find_existing_azuredevops_webhook", "setup_azuredevops_webhook",
        "remove_azuredevops_webhook"]
    # get_hosting_provider_config 按签名注入 provider/api_base，函数必须收这两个关键字
    for fn in fam:
        params = inspect.signature(fn).parameters
        assert "provider" in params and "api_base" in params


def test_setup_azuredevops_webhook_persists_secret_under_provider_key(monkeypatch):
    from src.domains.mgmt.user import db as mgmt_db
    from src.domains.mgmt.user import repo_manager as rm

    class _P:
        def setup_webhook(self, token, owner, repo, url, secret):
            return 55

        def remove_webhook(self, token, owner, repo, hook_id):
            raise AssertionError("不该回滚")

    stored = {}
    monkeypatch.setattr(rm, "_dialect_vcs_provider", lambda _p: _P())
    monkeypatch.setattr(mgmt_db, "set_managed_repo_webhook_secret",
                        lambda repo_key, secret: stored.update(
                            {"repo_key": repo_key, "secret": secret}) or True)

    hook_id = rm.setup_azuredevops_webhook("pat", "infra", "widget", "https://g/hook", "",
                                           provider="azuredevops")
    assert hook_id == 55
    assert stored["repo_key"] == "azuredevops:infra/widget"
    assert stored["secret"], "空密钥必须自动生成并落库"


def test_setup_azuredevops_webhook_rolls_back_when_secret_cannot_be_persisted(monkeypatch):
    from src.domains.mgmt.user import db as mgmt_db
    from src.domains.mgmt.user import repo_manager as rm

    removed = []

    class _P:
        def setup_webhook(self, token, owner, repo, url, secret):
            return 77

        def remove_webhook(self, token, owner, repo, hook_id):
            removed.append(hook_id)
            return True

    monkeypatch.setattr(rm, "_dialect_vcs_provider", lambda _p: _P())
    monkeypatch.setattr(mgmt_db, "set_managed_repo_webhook_secret",
                        lambda repo_key, secret: False)

    with pytest.raises(RuntimeError, match="could not be persisted"):
        rm.setup_azuredevops_webhook("pat", "infra", "widget", "https://g/hook", "",
                                     provider="azuredevops")
    assert removed == [77]


def test_azuredevops_is_hidden_by_default():
    from src.kernel.persistence.repositories_platform_object import _default_enabled

    assert _default_enabled("azuredevops") == 0, (
        "org 由部署方决定，未经确认不该出现在引导页")

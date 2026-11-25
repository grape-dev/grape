"""Issue #581：issues/pulls update labels 双通道适配测试.

覆盖：
- GitHub 通道：labels 数组 → 字符串数组直传（pulls update 仍接受 str|list）
- GitCode 通道：labels 数组 join 为逗号字符串（pulls update 逗号字符串原样透传保持存量行为）
- 空项/边界：空列表、纯空白项
- Pydantic 模型：pulls update labels 接受 str|list（CLI --json 数组不再 422）；
  issues update labels 仅接受字符串数组（#4323 收紧）
- 交叉引用：issues update 的标签类型拒绝（非数组 → 422、零上游调用）由
  tests/runtime/test_issue_4323_labels_type_validation.py 独占断言，本文件不重复
"""
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import IssueUpdateBody, PRUpdateBody, _normalize_labels, _provider_labels

UID = 98758
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_123"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "labels_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "labels_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


@pytest.fixture
def gitcode_calls(monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _fake_req)
    return recorded


@pytest.fixture
def github_calls(monkeypatch):
    recorded = []

    def _fake_gh_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        return {"ok": True, "echo": {"method": method, "url": url, "body": body}}

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _fake_gh_req)
    return recorded


# ---------------- 归一化入口单元测试 ----------------

def test_normalize_labels_str_splits_and_strips():
    assert _normalize_labels("bug, P1 , triaged") == ["bug", "P1", "triaged"]


def test_normalize_labels_list_coerces_and_strips():
    assert _normalize_labels(["bug", " P1 ", ""]) == ["bug", "P1"]


def test_normalize_labels_empty_variants():
    assert _normalize_labels("") == ""
    assert _normalize_labels(None) == ""
    assert _normalize_labels([]) == ""
    assert _normalize_labels(", ,") == ""


def test_normalize_labels_drops_empty_items_between_commas():
    assert _normalize_labels("bug,,P1,") == ["bug", "P1"]


# ---------------- 通道适配单元测试 ----------------

def test_provider_labels_github_string_to_array():
    assert _provider_labels("github", "bug,P1") == ["bug", "P1"]


def test_provider_labels_github_array_passthrough():
    assert _provider_labels("github", ["bug", "P1"]) == ["bug", "P1"]


def test_provider_labels_gitcode_string_passthrough():
    assert _provider_labels("gitcode", "bug,P1") == "bug,P1"


def test_provider_labels_gitcode_list_joined():
    assert _provider_labels("gitcode", ["bug", "P1"]) == "bug,P1"


def test_provider_labels_empty_passthrough():
    assert _provider_labels("github", "") == ""
    assert _provider_labels("gitcode", []) == ""


# ---------------- API 端点测试（GitHub 通道） ----------------
# issues update 的标签类型拒绝（非数组 → 422、零上游调用）按 #4323 归属集中在
# tests/runtime/test_issue_4323_labels_type_validation.py（GitHub / GitCode 两通道各一），
# 本文件只锁 #581 通道适配面（数组 → 上游形态），不重复断言同一行为。


def test_github_issues_update_labels_array_direct(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    assert github_calls[-1]["body"]["labels"] == ["bug", "P1"]


def test_github_pulls_update_labels_string_to_array(github_calls, _client):
    """GitHub "Update a pull request" 端点不接受 labels（422）——PR 标签必须走
    PATCH /issues/{n} 且为数组；/pulls payload 不得携带 labels 字段。"""
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"labels": "bug,P1"})
    assert r.status_code == 200
    assert len(github_calls) == 2
    pulls_call, issue_call = github_calls
    assert pulls_call["method"] == "PATCH" and pulls_call["url"].endswith("/pulls/9")
    assert "labels" not in pulls_call["body"]
    assert issue_call["method"] == "PATCH" and issue_call["url"].endswith("/issues/9")
    assert issue_call["body"] == {"labels": ["bug", "P1"]}


def test_github_pulls_update_title_only_no_issue_call(github_calls, _client):
    """仅改 title/body 时不得额外触发 /issues labels 请求。"""
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"title": "t"})
    assert r.status_code == 200
    assert len(github_calls) == 1
    assert github_calls[0]["url"].endswith("/pulls/9")


def test_github_empty_labels_omitted_from_payload(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": []})
    assert r.status_code == 200
    assert "labels" not in github_calls[-1]["body"]


# ---------------- API 端点测试（GitCode 通道回归） ----------------
# issues update 的标签类型拒绝（逗号字符串 → 422）同样归属 #4323 用例文件，此处不重复。

def test_gitcode_pulls_update_labels_string_passthrough(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"labels": "bug,P1"})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    assert last["body"]["labels"] == "bug,P1"


def test_gitcode_issues_update_labels_list_joined(gitcode_calls, _client):
    """GitCode 通道数组直传兜底：join 为逗号字符串（与字符串透传语义一致）。"""
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    assert gitcode_calls[-1]["body"]["labels"] == "bug,P1"


# ---------------- Pydantic 模型（#581 放宽 + #4323 issues 收紧） ----------------

def test_models_labels_type_acceptance():
    # issues update（#4323 收紧）：仅字符串数组；空值哨兵（未传/None/""）归一为 None＝不更新
    assert IssueUpdateBody(labels=["bug", "P1"]).labels == ["bug", "P1"]
    assert IssueUpdateBody(labels="").labels is None
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels="bug")
    # pulls update（#581 存量行为不变）：str|list 均可
    assert PRUpdateBody(labels="bug").labels == "bug"
    assert PRUpdateBody(labels=["bug", "P1"]).labels == ["bug", "P1"]


def test_model_rejects_other_types():
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=123)
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=["bug", 123])
    with pytest.raises(ValidationError):
        PRUpdateBody(labels=["bug", 123])

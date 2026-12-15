"""Issue #4323：issues update 的 `labels` 仅接受字符串数组（类型校验先于落库）。

背景（用户反馈 14059）：`labels` 传逗号分隔字符串曾被静默丢弃且仍返回 200。

覆盖：
- 非数组（含逗号分隔字符串/纯字符串/数字/布尔/对象）→ 422，错误信息含字段名
  `labels` 与期望类型（array of strings）
- 含非字符串元素的数组 → 422
- 拒绝路径零上游调用（校验先于任何写入，无部分写入）
- 字符串数组 → 200，既有通道适配不变（GitCode join 逗号串 / GitHub 数组）
- 空数组 → 200，labels 不进 payload（既有空值过滤语义不变）
- 空值哨兵：未传 / `null` / `""` 等价「不更新」（`[]` 亦不更新，无法清空标签）
- 机器契约：模型 schema 与落盘 openapi.json 的 labels 分支只含 array(string)/null，
  不含 string——与 docs/help 文档面的「仅字符串数组」一致（QA 复审硬违规 1）
- pulls update 的 labels 已划出会话写面（#6383），pulls update 会话通道 403；模型层类型放宽仅存于用户级凭据通道
"""
import json
import pathlib

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.api.git_repo_api import IssueUpdateBody

UID = 43231
OWNER = "o"
REPO = "hello"
BOT = "bot_tok_4323"


@pytest.fixture(autouse=True)
def _client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = \
        lambda: {"id": UID, "username": "labels_type_tester", "auth_type": "session_token",
                 "agent_type": "vod", "user_id": 0, "session_key": "s1",
                 "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: BOT)
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: BOT)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _override_user(repo_key: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "labels_type_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": repo_key}


@pytest.fixture
def gitcode_calls(monkeypatch):
    recorded = []

    def _fake_req(method, url, token="", body=None):
        recorded.append({"method": method, "url": url, "token": token, "body": body})
        # title 回取（#640 gitcode owner-path PATCH 必填 title 自动回填）
        return {"ok": True, "echo": {"method": method, "url": url, "body": body},
                "title": "t"}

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


# ---------------- 模型层：类型断言（校验层入口） ----------------

def test_model_accepts_string_array():
    assert IssueUpdateBody(labels=["bug", "P1"]).labels == ["bug", "P1"]


def test_model_empty_sentinel_unchanged():
    # 空值哨兵语义保持：未传 / None / "" 等同「未提供」→ 归一为 None。
    # 端点侧 _provider_labels(None) → ""，故「labels 不进 payload」行为不变。
    assert IssueUpdateBody(labels="").labels is None
    assert IssueUpdateBody(labels=None).labels is None
    assert IssueUpdateBody().labels is None
    # [] 亦为「不更新」（无法用空数组清空标签），由端点空值过滤丢弃
    assert IssueUpdateBody(labels=[]).labels == []


def test_model_rejects_string_labels():
    with pytest.raises(ValidationError) as ei:
        IssueUpdateBody(labels="onboarding,spec-ready,triaged")
    assert "'labels'" in str(ei.value)
    assert "array of strings" in str(ei.value)


def test_model_rejects_non_string_array_items():
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=["bug", 123])
    with pytest.raises(ValidationError):
        IssueUpdateBody(labels=["bug", None])


# ---------------- 契约层：schema 分支必须与文档面一致（仅数组/null） ----------------

def _labels_branches(prop: dict) -> list:
    branches = prop.get("anyOf") or [prop]
    return [b for b in branches if isinstance(b, dict)]


def test_model_schema_labels_array_only():
    """模型 schema 只 advertise array(string) / null，不含 string 分支。"""
    prop = IssueUpdateBody.model_json_schema()["properties"]["labels"]
    types = {b.get("type") for b in _labels_branches(prop)}
    assert types == {"array", "null"}, prop
    for b in _labels_branches(prop):
        if b.get("type") == "array":
            assert b["items"]["type"] == "string"


def test_shipped_openapi_json_labels_array_only():
    """落盘机器契约（/static/openapi.json 唯一权威副本）同口径——按契约生成的
    消费方不会再把逗号字符串当合法入参（QA 复审硬违规 1 的回归锁）。"""
    root = pathlib.Path(__file__).resolve().parents[2]
    doc = json.loads((root / "src/api/frontend/shell/openapi.json").read_text(encoding="utf-8"))
    prop = doc["components"]["schemas"]["IssueUpdateBody"]["properties"]["labels"]
    types = {b.get("type") for b in _labels_branches(prop)}
    assert types == {"array", "null"}, prop
    assert "array of strings" in prop["description"]


# ---------------- API 级：非法类型 → 422（校验先于写入） ----------------

@pytest.mark.parametrize("bad", [
    "onboarding,spec-ready,triaged",   # 逗号分隔字符串（用户反馈原文形态）
    "bug",                             # 纯字符串
    123,                               # 数字
    True,                              # 布尔
    {"name": "bug"},                   # 对象
])
def test_issues_update_labels_non_array_rejected_422(gitcode_calls, _client, bad):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": bad})
    assert r.status_code == 422
    detail = str(r.json())
    assert "'labels'" in detail
    assert "array of strings" in detail
    # 校验先于落库：拒绝路径零上游调用（含 title 回取），无部分写入
    assert gitcode_calls == []


def test_issues_update_labels_array_with_non_string_rejected_422(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": ["bug", 123]})
    assert r.status_code == 422
    assert "array of strings" in str(r.json())
    assert gitcode_calls == []


def test_issues_update_bad_labels_with_other_fields_atomic_reject(gitcode_calls, _client):
    """labels 非法时同请求其它字段（state/milestone）一并拒绝——无部分写入。"""
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"state": "close", "labels": "bug,P1"})
    assert r.status_code == 422
    assert gitcode_calls == []


def test_github_issues_update_labels_string_rejected_422(github_calls, _client):
    """类型校验在请求校验层，与 provider 无关——GitHub 通道同样 422 零上游调用。"""
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": "bug,P1"})
    assert r.status_code == 422
    assert github_calls == []


# ---------------- API 级：合法数组 → 既有行为不变 ----------------

def test_gitcode_issues_update_labels_array_joined(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    last = gitcode_calls[-1]
    assert last["method"] == "PATCH"
    assert last["body"]["labels"] == "bug,P1"


def test_github_issues_update_labels_array_forwarded(github_calls, _client):
    _override_user(f"github:{OWNER}/{REPO}")
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7",
                      json={"labels": ["bug", "P1"]})
    assert r.status_code == 200
    assert github_calls[-1]["body"]["labels"] == ["bug", "P1"]


def test_issues_update_labels_empty_array_omitted_from_payload(gitcode_calls, _client):
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/issues/7", json={"labels": []})
    assert r.status_code == 200
    assert "labels" not in gitcode_calls[-1]["body"]


def test_gitcode_pulls_update_labels_denied_before_upstream(gitcode_calls, _client):
    """#6383 起 labels 划出会话写面：#581 的 pulls str|list 透传不再对会话 token 开放。"""
    r = _client.patch(f"/api/git-repo/{OWNER}/{REPO}/pulls/9", json={"labels": "bug,P1"})
    assert r.status_code == 403
    assert r.json()["detail"]["error_code"] == "session_token_scope_denied"
    assert gitcode_calls == []

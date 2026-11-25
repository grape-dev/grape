"""Issue #4318：issues update 回填原文 body 不再叠加 grape-auto-comment 水印。

缺陷：仅更新 labels/assignee/milestone/state，并用 issues get 回填原文 body 时，
服务端在整体覆盖语义下把 `<!-- grape-auto-comment -->` 追加到 body 末尾，导致
标准回填流程每次叠加一次（实测 23064 → 23092 字符）。

修复：更新前读回当前 body，与提交 body 一致时跳过 body 字段只提交元数据；
标记追加保持幂等（body 已含完整标记串则不再追加）。

覆盖：
- API 路径（update_issue）：仅元数据 + 原文回填 → 不发 body 字段、body 前后一致。
- CLI 路径（/api/git-repo 端点）：连续多次回填 → body 长度不增长、无重复标记。
- body 确有变更 → 正常更新并追加一次标记。
- body 已含标记且内容变更 → 不重复追加。
"""

import importlib

import pytest
from fastapi.testclient import TestClient

gra = importlib.import_module("src.api.git_repo_api")

MARKER = "<!-- grape-auto-comment -->"
OWNER = "grape-dev"
REPO = "grape"
NUMBER = 4318
_USER = {"auth_type": "session_token", "id": "7", "username": "alice"}


class _FakeUpstream:
    """有状态上游：GET 回显当前 body，PATCH 落库 body，用于模拟连续回填。"""

    def __init__(self, body: str):
        self.body = body
        self.calls = []

    def __call__(self, provider, method, url, token, payload=None):
        self.calls.append({"method": method, "url": url, "payload": payload})
        if method == "GET":
            return {"number": NUMBER, "title": "issue title", "body": self.body}
        if payload and "body" in payload:
            self.body = payload["body"]
        return {"number": NUMBER, "title": "issue title", "body": self.body}

    @property
    def patches(self):
        return [c for c in self.calls if c["method"] == "PATCH"]


@pytest.fixture
def install_upstream(monkeypatch):
    def _install(body: str) -> _FakeUpstream:
        fake = _FakeUpstream(body)
        monkeypatch.setattr(gra, "_vcs_req", fake)
        monkeypatch.setattr(gra, "_repo_token", lambda *a, **k: "tok")
        return fake

    return _install


# ---------- API 路径：仅元数据 + 原文回填 ----------


def test_metadata_only_readback_skips_body_field(install_upstream):
    current = "原始描述正文，不含任何水印。"
    up = install_upstream(current)

    gra.update_issue(OWNER, REPO, NUMBER,
                     gra.IssueUpdateBody(labels=["bug","P1"], body=current),
                     user=_USER, p="gitcode")

    assert len(up.patches) == 1
    assert "body" not in up.patches[0]["payload"], "body 与现值一致时不得提交 body 字段"
    assert up.body == current, "仅改元数据时 body 必须前后完全一致"


def test_repeated_metadata_readback_does_not_grow_body(install_upstream):
    current = "原始描述正文，不含任何水印。"
    up = install_upstream(current)
    baseline_len = len(up.body)

    for _ in range(5):
        readback = up.body
        gra.update_issue(OWNER, REPO, NUMBER,
                         gra.IssueUpdateBody(labels=["bug"], state="close", body=readback),
                         user=_USER, p="gitcode")

    assert up.body == current
    assert len(up.body) == baseline_len
    assert MARKER not in up.body
    assert all("body" not in p["payload"] for p in up.patches)


# ---------- body 确有变更 ----------


def test_changed_body_updates_and_appends_marker_once(install_upstream):
    up = install_upstream("旧正文")

    gra.update_issue(OWNER, REPO, NUMBER,
                     gra.IssueUpdateBody(body="全新正文内容"),
                     user=_USER, p="gitcode")

    sent = up.patches[0]["payload"]["body"]
    assert sent.startswith("全新正文内容")
    assert sent.count(MARKER) == 1
    assert up.body == sent


def test_changed_body_already_has_marker_not_duplicated(install_upstream):
    current = f"旧正文\n\n{MARKER}"
    up = install_upstream(current)

    gra.update_issue(OWNER, REPO, NUMBER,
                     gra.IssueUpdateBody(body=f"更新后正文\n\n{MARKER}"),
                     user=_USER, p="gitcode")

    sent = up.patches[0]["payload"]["body"]
    assert sent.startswith("更新后正文")
    assert sent.count(MARKER) == 1, "已含完整标记串时不得重复追加"


# ---------- CLI 路径（/api/git-repo 端点）：连续回填 ----------


@pytest.fixture
def cli_client(install_upstream, monkeypatch):
    from src.api.main import app
    from src.api.deps import get_current_user_or_api_key

    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 98701, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "bot_tok")
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_cli_readback_roundtrips_keep_body_identical(cli_client, install_upstream):
    current = "CLI 回填路径的原始正文。"
    up = install_upstream(current)
    base = f"/api/git-repo/{OWNER}/{REPO}/issues/{NUMBER}"

    for _ in range(3):
        r = cli_client.patch(base, json={"labels": ["bug"], "body": up.body})
        assert r.status_code == 200

    assert up.body == current
    assert len(up.body) == len(current)
    assert MARKER not in up.body
    assert all("body" not in p["payload"] for p in up.patches)


def test_cli_changed_body_still_updates(cli_client, install_upstream):
    up = install_upstream("旧正文")
    base = f"/api/git-repo/{OWNER}/{REPO}/issues/{NUMBER}"

    r = cli_client.patch(base, json={"body": "CLI 新正文"})
    assert r.status_code == 200

    sent = up.patches[0]["payload"]["body"]
    assert sent.startswith("CLI 新正文")
    assert sent.count(MARKER) == 1
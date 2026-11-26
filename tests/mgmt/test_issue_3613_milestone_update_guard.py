"""Issue #3613：issues update `milestone_id` 静默失效的 HTTP 契约回归。

用户症状（grape 0.3.4 实测）：PATCH 携带 `milestone_id` 返回 200，body/labels/assignee
生效，但回读 issue.milestone=null —— 「200 假成功」。

本用例锁定公开契约（`PATCH /api/git-repo/{owner}/{repo}/issues/{number}`，CLI
`grape git-repo issues update` 的落点）：

- AC1：已存在且可见的里程碑，分别传 id 与 number → 2xx 且回显回读 milestone；
- AC2：上游 PATCH 200 但未挂载 milestone → 422，绝不 200；
- AC2 强约束：回读校验不得取决于 PATCH 响应形状——空体/数组/带 error 的 200 响应
  同样必须回读比对（此前的 `isinstance(resp, dict) and "error" not in resp` 门槛
  会让这些形状直接 200 假成功）；
- AC3：里程碑不存在 → 400（预校验，无 PATCH）；列表 403 → 403 透传。
"""
import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_current_user_or_api_key
from src.api.main import app
from src.domains.mgmt.user.repo_manager import UpstreamAPIError

OWNER, REPO, ISSUE = "o", "hello", 1
URL = f"/api/git-repo/{OWNER}/{REPO}/issues/{ISSUE}"

# 用户实测的里程碑形态：number=1，内部 id=19721992（id 仅由 url 尾部补出）
MILESTONES = [{"number": 1, "title": "v1", "state": "active",
               "url": f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/milestones/19721992"}]
MOUNTED = {"number": 1, "title": "v1",
           "url": f"https://gitcode.com/api/v5/repos/{OWNER}/{REPO}/milestones/19721992"}


@pytest.fixture
def client(monkeypatch):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": 1, "username": "u", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "repo_key": f"gitcode:{OWNER}/{REPO}"}
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "tok")
    yield TestClient(app)
    app.dependency_overrides.clear()


def _upstream(monkeypatch, *, reads, patch_resp=None, milestones=MILESTONES,
              milestones_status=None):
    """Mock 上游：GET milestones / GET issue（按序回放）/ PATCH issue。"""
    import src.domains.mgmt.user.repo_manager as rm
    calls = []
    state = {"n": 0}

    def fake_req(method, url, token="", body=None):
        calls.append({"method": method, "url": url, "body": body})
        if method == "GET" and "/milestones" in url:
            if milestones_status is not None:
                raise UpstreamAPIError("GET", url, milestones_status, "forbidden")
            return milestones
        if method == "GET":
            i = min(state["n"], len(reads) - 1)
            state["n"] += 1
            return reads[i]
        return patch_resp

    monkeypatch.setattr(rm, "_req", fake_req)
    return calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]


@pytest.mark.parametrize("milestone_id", [19721992, 1])
def test_existing_milestone_mounts_and_echoes_readback(client, monkeypatch, milestone_id):
    """AC1：id 与 number 两种形态都能挂载，响应回显回读 milestone（含补出的 id）。"""
    calls = _upstream(monkeypatch, reads=[
        {"title": "t", "milestone": None},
        {"title": "t", "milestone": MOUNTED},
    ], patch_resp={"number": ISSUE, "state": "open"})
    r = client.patch(URL, json={"milestone_id": milestone_id})
    assert r.status_code == 200
    assert r.json()["milestone"]["number"] == 1
    assert r.json()["milestone"]["id"] == 19721992
    assert _patches(calls)[0]["body"]["milestone"] == 1  # 上游写入口径 = number


@pytest.mark.parametrize("patch_resp", [
    {"number": ISSUE, "state": "open"},            # 普通 dict（既有守卫路径）
    {"error": "milestone invalid"},                # 200 + error 信封
    None,                                          # 200 + 空体
    [{"number": ISSUE}],                           # 200 + 数组体
], ids=["dict", "error-envelope", "empty-body", "list-body"])
def test_upstream_ignored_milestone_never_returns_200(client, monkeypatch, patch_resp):
    """AC2：PATCH 200 但回读 milestone=null → 422，任何响应形状都不得 200 假成功。"""
    _upstream(monkeypatch, reads=[
        {"title": "t", "milestone": None},
        {"title": "t", "milestone": None},
    ], patch_resp=patch_resp)
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == 422
    assert "未生效" in r.json()["detail"]["message"]


def test_upstream_error_envelope_with_mounted_milestone_is_verified_success(client, monkeypatch):
    """AC2 兜底：上游 200 带 error 但 milestone 确已挂载 → 以回读为准返回回显 + warnings。"""
    _upstream(monkeypatch, reads=[
        {"title": "t", "milestone": None},
        {"title": "t", "milestone": MOUNTED},
    ], patch_resp={"error": "milestone invalid"})
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 200
    assert r.json()["milestone"]["number"] == 1
    assert any("milestone invalid" in w for w in r.json()["warnings"])


def test_missing_milestone_is_400_without_patch(client, monkeypatch):
    """AC3：里程碑不存在 → 400 预校验拦截，且不发 PATCH（不清空既有值）。"""
    calls = _upstream(monkeypatch, reads=[{"title": "t", "milestone": None}],
                      milestones=[{"number": 850012, "title": "weekly-03"}])
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 400
    assert "不存在" in r.json()["detail"]["message"]
    assert _patches(calls) == []


def test_permission_denied_milestone_list_propagates_403(client, monkeypatch):
    """AC3：里程碑不可见/无权限（上游 403）→ 403 透传，不落成 400/422/502。"""
    _upstream(monkeypatch, reads=[{"title": "t", "milestone": None}], milestones_status=403)
    r = client.patch(URL, json={"milestone_id": 19721992})
    assert r.status_code == 403
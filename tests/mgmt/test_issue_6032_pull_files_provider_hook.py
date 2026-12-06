"""Issue #6032：pulls files 方言归一在 provider 钩子收口，路由层零平台分支。

seam（公开 HTTP 端点 + 源级守卫，不测内部实现细节）：
- GET /api/git-repo/{owner}/{repo}/pulls/{n}/files、GET .../pulls/{n}
    上游 `{changes: [...]}`（GitLab 方言）经 provider 钩子归一后才进入路由层形态识别；
- 路由层 `_pull_files_*` 助手不含任何 GitLab 方言字段派生（new_path/old_path →
  filename、new_file/deleted_file/renamed_file → status、changes/overflow）；
- 非 GitLab provider 拿到同一方言形态时不再"顺手"识别（未知形态 → 显式 null），
  证明形态识别与平台名无关，方言只活在 provider 模块里。
"""
from __future__ import annotations

import inspect

import pytest
from fastapi.testclient import TestClient

import src.api.git_repo_api as gr
import src.domains.runtime.vcs.providers.gitlab as gl
from src.api.deps import get_current_user_or_api_key
from src.api.main import app

OWNER = "o"
REPO = "hello"
BASE = f"/api/git-repo/{OWNER}/{REPO}"
UID = 6032


def _override_user(provider: str):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"{provider}:{OWNER}/{REPO}",
    }


@pytest.fixture(autouse=True)
def _client():
    _override_user("gitcpplaceholder")
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture()
def upstream_changes(monkeypatch):
    """上游 /merge_requests/{n}/changes 响应（GitLab 方言），记录调用以便断言。"""
    calls: list = []
    changes = [{"old_path": "a.py", "new_path": "a.py", "new_file": True,
                "diff": "@@ -0,0 +1 @@\n+a"},
               {"old_path": "b.py", "new_path": "c.py", "renamed_file": True,
                "diff": "@@ -1 +1 @@\n-b"}]

    def _req(provider, method, url, token="", body=None):
        calls.append((method, url))
        if "/changes" in url or "/files" in url:
            return {"changes": changes}
        return {"number": 9, "title": "t"}

    monkeypatch.setattr(gr, "_vcs_req", _req)
    monkeypatch.setattr(gr, "_repo_token", lambda *a, **k: "tok")
    return calls


def _spy_normalize(monkeypatch):
    """记录 provider 钩子调用次数，并保持原行为。"""
    seen: list = []
    orig = gl.normalize_pull_files

    def _hook(resp):
        seen.append(resp)
        return orig(resp)

    monkeypatch.setattr(gl, "normalize_pull_files", _hook)
    return seen


def test_files_endpoint_consumes_provider_hook(monkeypatch, _client, upstream_changes):
    """方言归一由 provider 钩子提供：files 端点输出仍是可读文件对象（契约不变）。"""
    _override_user("gitlab")
    seen = _spy_normalize(monkeypatch)
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert len(seen) == 1, "files 端点必须经 provider 归一钩子"
    assert [f["filename"] for f in body["files"]] == ["a.py", "c.py"]
    assert [f["status"] for f in body["files"]] == ["added", "renamed"]
    assert body["_pagination"]["changed_files"] == 2


def test_get_endpoint_backfill_consumes_provider_hook(monkeypatch, _client, upstream_changes):
    """pulls get 的统计回填走同一钩子（同一份上游响应 → 同一口径）。"""
    _override_user("gitlab")
    seen = _spy_normalize(monkeypatch)
    body = _client.get(f"{BASE}/pulls/9").json()
    assert len(seen) == 1
    assert body["changed_files"] == 2
    # /changes 不返回逐文件行数 → 显式 null（不静默当 0）
    assert body["additions"] is None
    assert body["deletions"] is None


def test_hook_failure_degrades_to_explicit_null(monkeypatch, _client, upstream_changes):
    """钩子异常（provider 侧故障）→ 显式 null，端点 200 不阻断、不静默当 0。"""
    _override_user("gitlab")

    def _boom(resp):
        raise RuntimeError("normalize exploded")

    monkeypatch.setattr(gl, "normalize_pull_files", _boom)
    r = _client.get(f"{BASE}/pulls/9/files")
    assert r.status_code == 200
    assert r.json()["files"] == []
    assert r.json()["_pagination"]["changed_files"] is None


def test_gitlab_dialect_not_recognized_without_provider_hook(monkeypatch, _client,
                                                             upstream_changes):
    """非 GitLab provider 收到同一方言形态 → 未知形态显式 null（路由层无平台分支）。"""
    _override_user("gitcode")
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert body["files"] == []
    assert body["_pagination"]["changed_files"] is None


# ------------------------------------------------- 源级守卫：路由层零方言派生

_DIALECT_LITERALS = ('"changes"', "'changes'", '"overflow"', "'overflow'",
                     '"new_path"', "'new_path'", '"old_path"', "'old_path'",
                     '"new_file"', "'new_file'", '"deleted_file"', "'deleted_file'",
                     '"renamed_file"', "'renamed_file'")

#: Issue #6022/#6032 的 pulls files 与统计回填链路（路由层侧）
_ROUTE_PULL_FILES_FUNCS = ("_pull_files_payload", "_pull_files_normalize",
                           "_pull_files_fetch_all", "_pull_stats_from_files",
                           "_pull_page_total", "_backfill_pull_stats",
                           "list_pull_files", "get_pull")


def test_route_layer_has_zero_gitlab_dialect_derivation():
    """路由层不得再派生 GitLab 方言字段：映射只允许出现在 provider 钩子里。"""
    offenders = []
    for name in _ROUTE_PULL_FILES_FUNCS:
        fn = getattr(gr, name, None)
        assert callable(fn), f"路由层缺少 {name}（函数改名需同步本守卫）"
        src = inspect.getsource(fn)
        for token in _DIALECT_LITERALS:
            if token in src:
                offenders.append(f"{name}: {token}")
    assert offenders == [], f"路由层出现 GitLab 方言字段派生：{offenders}"


def test_route_layer_dialect_mapper_removed():
    """`_pull_file_from_change` 已下移 provider：路由层不得保留同名副本。"""
    assert not hasattr(gr, "_pull_file_from_change")
    assert "new_path" in inspect.getsource(gl.normalize_pull_files_item)

# ------------------------------------- 源级守卫：provider 参数必传（QA Standards-2）

def test_pull_files_helpers_require_explicit_provider():
    """`provider`（`_pull_files_normalize` 为 `p`）无默认值，且 shape 侧要求 keyword-only。

    漏传 provider 不报错时，GitLab 方言会静默退化成「未知形态 → 显式 null」
    （端点仍 200、统计静默变 null）；旧位置形态 `(resp, page, per_page)` 又会被
    错位成「page 当 provider」。两种都必须在该层炸成 ``TypeError``，让漏传在开发期暴露。
    """
    payload_sig = inspect.signature(gr._pull_files_payload)
    provider = payload_sig.parameters["provider"]
    assert provider.default is inspect.Parameter.empty, \
        "_pull_files_payload 的 provider 不得有默认值（漏传必须 TypeError）"
    with pytest.raises(TypeError):
        gr._pull_files_payload({"files": []})

    normalize_sig = inspect.signature(gr._pull_files_normalize)
    p = normalize_sig.parameters["p"]
    assert p.default is inspect.Parameter.empty, \
        "_pull_files_normalize 的 provider 不得有默认值"
    assert p.kind is inspect.Parameter.KEYWORD_ONLY, \
        "provider 需 keyword-only，否则旧位置调用 (resp, page, per_page) 会静默错位"
    with pytest.raises(TypeError):
        gr._pull_files_normalize({"files": []})
    with pytest.raises(TypeError):
        gr._pull_files_normalize({"files": []}, 1, 100)

    # 显式传 provider 的正常路径不变（keyword-only 不改变行为）
    known = gr._pull_files_normalize({"files": [{"filename": "a.py"}], "truncated": False},
                                     p="gitlab")
    assert [f["filename"] for f in known["files"]] == ["a.py"]
    assert known["_pagination"]["changed_files"] == 1

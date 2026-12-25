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
    seen: list = []
    orig = gl.normalize_pull_files

    def _hook(resp):
        seen.append(resp)
        return orig(resp)

    monkeypatch.setattr(gl, "normalize_pull_files", _hook)
    return seen


def test_files_endpoint_consumes_provider_hook(monkeypatch, _client, upstream_changes):
    _override_user("gitlab")
    seen = _spy_normalize(monkeypatch)
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert len(seen) == 1, "files 端点必须经 provider 归一钩子"
    assert [f["filename"] for f in body["files"]] == ["a.py", "c.py"]
    assert [f["status"] for f in body["files"]] == ["added", "renamed"]
    assert body["_pagination"]["changed_files"] == 2


def test_get_endpoint_backfill_consumes_provider_hook(monkeypatch, _client, upstream_changes):
    _override_user("gitlab")
    seen = _spy_normalize(monkeypatch)
    body = _client.get(f"{BASE}/pulls/9").json()
    assert len(seen) == 1
    assert body["changed_files"] == 2
    assert body["additions"] is None
    assert body["deletions"] is None


def test_hook_failure_degrades_to_explicit_null(monkeypatch, _client, upstream_changes):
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
    _override_user("gitcode")
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert body["files"] == []
    assert body["_pagination"]["changed_files"] is None



_DIALECT_LITERALS = ('"changes"', "'changes'", '"overflow"', "'overflow'",
                     '"new_path"', "'new_path'", '"old_path"', "'old_path'",
                     '"new_file"', "'new_file'", '"deleted_file"', "'deleted_file'",
                     '"renamed_file"', "'renamed_file'")

_ROUTE_PULL_FILES_FUNCS = ("_pull_files_payload", "_pull_files_normalize",
                           "_pull_files_fetch_all", "_pull_stats_from_files",
                           "_pull_page_total", "_backfill_pull_stats",
                           "list_pull_files", "get_pull")


def test_route_layer_has_zero_gitlab_dialect_derivation():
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
    assert not hasattr(gr, "_pull_file_from_change")
    assert "new_path" in inspect.getsource(gl.normalize_pull_files_item)


def test_pull_files_helpers_require_explicit_provider():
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

    known = gr._pull_files_normalize({"files": [{"filename": "a.py"}], "truncated": False},
                                     p="gitlab")
    assert [f["filename"] for f in known["files"]] == ["a.py"]
    assert known["_pagination"]["changed_files"] == 1

"""/issues 列表进程内 TTL 缓存（2026-11-27 上收）。

锁定三件事：
1. 缓存键按仓库归一（owner/repo 大小写不敏感），与调用方 token 无关；
2. 写入即返回预序列化字节，命中直接以 bytes 返回（省掉 FastAPI 逐次编码）；
3. TTL=0 完全关闭；按仓库失效只清该仓条目。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

import src.api.git_repo_api as G


class _Resp:
    """Recorded upstream call."""

    def __init__(self, payload):
        self.payload = payload


@pytest.fixture(autouse=True)
def _clean_cache():
    G.clear_git_repo_issues_cache()
    yield
    G.clear_git_repo_issues_cache()


def test_cache_key_is_repo_normalized():
    a = G._issues_cache_key("gitcode", "Owner", "Repo", "all", 1, 100)
    b = G._issues_cache_key("gitcode", "owner", "repo", "all", 1, 100)
    assert a == b
    # 分页与 state 参与键
    assert a != G._issues_cache_key("gitcode", "owner", "repo", "open", 1, 100)
    assert a != G._issues_cache_key("gitcode", "owner", "repo", "all", 2, 100)


def test_put_returns_preserialized_bytes_and_hit_returns_same_bytes():
    key = G._issues_cache_key("gitcode", "o", "r", "all", 1, 50)
    payload = [{"number": 1, "title": "标题"}]
    raw = G._issues_cache_put(key, payload)
    assert isinstance(raw, bytes)
    # ensure_ascii=False + 紧凑分隔符：中文原样、无多余空格
    assert "标题".encode() in raw
    assert b", " not in raw
    assert G._issues_cache_get(key) == raw


def test_ttl_zero_disables_cache(monkeypatch):
    monkeypatch.setattr(G, "_ISSUES_LIST_CACHE_TTL", 0.0)
    key = G._issues_cache_key("gitcode", "o", "r", "open", 1, 20)
    assert G._issues_cache_put(key, [{"number": 2}]) is None
    assert G._issues_cache_get(key) is None


def test_invalidate_scoped_to_repo():
    k1 = G._issues_cache_key("gitcode", "o", "r1", "all", 1, 100)
    k2 = G._issues_cache_key("gitcode", "o", "r2", "all", 1, 100)
    G._issues_cache_put(k1, [{"number": 1}])
    G._issues_cache_put(k2, [{"number": 2}])
    assert G._issues_cache_invalidate("gitcode", "o", "r1") == 1
    assert G._issues_cache_get(k1) is None
    assert G._issues_cache_get(k2) is not None


def test_non_cacheable_payload_is_not_cached():
    key = G._issues_cache_key("gitcode", "o", "r", "all", 1, 100)
    assert G._issues_cache_put(key, object()) is None
    assert G._issues_cache_get(key) is None


def test_list_issues_serves_second_call_from_cache(monkeypatch):
    """同仓库同页第二次请求不再打上游，且返回同一份字节。"""
    calls = []

    def _fake_vcs_req(provider, method, url, token):
        calls.append((method, url))
        return [{"number": 9, "title": "cached"}] if len(calls) == 1 else [{"number": 9, "title": "fresh"}]

    monkeypatch.setattr(G, "_repo_token", lambda owner, repo, user, p: "tok")
    monkeypatch.setattr(G, "_vcs_req", _fake_vcs_req)
    monkeypatch.setattr(G, "translate_query_state", lambda p, s: s)

    user = {"id": 1, "username": "u"}
    first = G.list_issues("o", "r", "all", 1, 100, user=user, p="gitcode")
    second = G.list_issues("o", "r", "all", 1, 100, user=user, p="gitcode")
    assert len(calls) == 1
    assert first.body == second.body
    assert b'"title":"cached"' in second.body
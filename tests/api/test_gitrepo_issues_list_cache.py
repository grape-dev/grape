"""/issues 列表进程内 TTL 缓存（2026-11-27 上收）。

锁定四件事：
1. 缓存键按仓库归一（owner/repo 大小写不敏感），且**带调用方身份分桶**——chat 会话用
   用户自己的 token，跨用户复用缓存会跳过上游仓权限判定（PR #2502 审查 A9）；
2. 写入即返回预序列化字节，命中直接以 bytes 返回（省掉 FastAPI 逐次编码）；
3. TTL=0 完全关闭；env 取值非法只回落默认，不打死 import；
4. 不做「按仓手动失效」的假入口：该函数 0 调用点，已删（审查 O4.1）。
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
    a = G._issues_cache_key("gitcode", "Owner", "Repo", "all", 1, 100, "bot")
    b = G._issues_cache_key("gitcode", "owner", "repo", "all", 1, 100, "bot")
    assert a == b
    # 分页与 state 参与键
    assert a != G._issues_cache_key("gitcode", "owner", "repo", "open", 1, 100, "bot")
    assert a != G._issues_cache_key("gitcode", "owner", "repo", "all", 2, 100, "bot")
    # 身份分桶参与键：bot 桶与 chat 用户桶不得互相命中
    assert a != G._issues_cache_key("gitcode", "owner", "repo", "all", 1, 100, "chat:7:u7")


def test_cache_scope_follows_credential_identity():
    assert G._issues_cache_scope({"agent_type": "chat", "id": 7, "username": "u7"}) == "chat:7:u7"
    assert G._issues_cache_scope({"agent_type": "chat", "id": 8, "username": "u8"}) != \
        G._issues_cache_scope({"agent_type": "chat", "id": 7, "username": "u7"})
    # worker/agent 全部落在同一个 bot 桶（枚举热路径命中率不受影响）
    assert G._issues_cache_scope({"agent_type": "agent", "id": 5}) == "bot"
    assert G._issues_cache_scope({}) == "bot"


def test_put_returns_preserialized_bytes_and_hit_returns_same_bytes():
    key = G._issues_cache_key("gitcode", "o", "r", "all", 1, 50, "bot")
    payload = [{"number": 1, "title": "标题"}]
    raw = G._issues_cache_put(key, payload)
    assert isinstance(raw, bytes)
    # ensure_ascii=False + 紧凑分隔符：中文原样、无多余空格
    assert "标题".encode() in raw
    assert b", " not in raw
    assert G._issues_cache_get(key) == raw


def test_ttl_zero_disables_cache(monkeypatch):
    monkeypatch.setattr(G, "_ISSUES_LIST_CACHE_TTL", 0.0)
    key = G._issues_cache_key("gitcode", "o", "r", "open", 1, 20, "bot")
    assert G._issues_cache_put(key, [{"number": 2}]) is None
    assert G._issues_cache_get(key) is None


def test_clear_all_reports_and_empties_entries():
    k1 = G._issues_cache_key("gitcode", "o", "r1", "all", 1, 100, "bot")
    k2 = G._issues_cache_key("gitcode", "o", "r2", "all", 1, 100, "bot")
    G._issues_cache_put(k1, [{"number": 1}])
    G._issues_cache_put(k2, [{"number": 2}])
    assert G.clear_git_repo_issues_cache() == 2
    assert G._issues_cache_get(k1) is None and G._issues_cache_get(k2) is None


def test_invalid_env_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("GRAPE_GITREPO_ISSUES_CACHE_TTL", "3o0s")
    assert G._env_number("GRAPE_GITREPO_ISSUES_CACHE_TTL", 300.0, float) == 300.0
    monkeypatch.setenv("GRAPE_GITREPO_ISSUES_CACHE_MAX", "0")
    assert G._env_number("GRAPE_GITREPO_ISSUES_CACHE_MAX", 512, int) == 512


def test_non_cacheable_payload_is_not_cached():
    key = G._issues_cache_key("gitcode", "o", "r", "all", 1, 100, "bot")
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

    user = {"id": 1, "username": "u", "agent_type": "agent"}
    first = G.list_issues("o", "r", "all", 1, 100, user=user, p="gitcode")
    second = G.list_issues("o", "r", "all", 1, 100, user=user, p="gitcode")
    assert len(calls) == 1
    assert first.body == second.body
    assert b'"title":"cached"' in second.body

def test_chat_users_do_not_share_cache(monkeypatch):
    """A9 回归：两位 chat 用户交替请求同仓同页，必须各打一次上游。

    缓存命中会跳过上游的仓权限判定——共用桶等于让无权限的用户读到别人缓存下来的
    私有仓 issue 列表。bot 桶不受影响（worker 枚举热路径命中率不变）。
    """
    calls = []

    def _fake_vcs_req(provider, method, url, token):
        calls.append(token)
        return [{"number": int(token.split("-")[-1])}]

    monkeypatch.setattr(G, "_repo_token", lambda owner, repo, user, p: f"tok-{user['id']}")
    monkeypatch.setattr(G, "_vcs_req", _fake_vcs_req)
    monkeypatch.setattr(G, "translate_query_state", lambda p, s: s)

    ua = {"id": 11, "username": "ua", "agent_type": "chat"}
    ub = {"id": 22, "username": "ub", "agent_type": "chat"}
    G.list_issues("o", "r", "all", 1, 100, user=ua, p="gitcode")
    G.list_issues("o", "r", "all", 1, 100, user=ub, p="gitcode")
    assert calls == ["tok-11", "tok-22"], "chat 用户必须各打一次上游，不得跨用户命中缓存"
    # 同一用户重复请求才走缓存
    G.list_issues("o", "r", "all", 1, 100, user=ua, p="gitcode")
    assert calls == ["tok-11", "tok-22"]

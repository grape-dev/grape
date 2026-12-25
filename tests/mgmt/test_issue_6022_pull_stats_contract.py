
import pytest
from fastapi.testclient import TestClient

import src.api.git_repo_api as gr
from src.api.main import app
from src.api.deps import get_current_user_or_api_key

OWNER = "o"
REPO = "hello"
BASE = f"/api/git-repo/{OWNER}/{REPO}"
UID = 6022


@pytest.fixture(autouse=True)
def _bot_token(monkeypatch):
    monkeypatch.setattr("src.domains.mgmt.user.db.get_gitcode_token", lambda *a, **k: "tok")
    monkeypatch.setattr("src.domains.mgmt.user.db.get_github_token", lambda *a, **k: "tok")


@pytest.fixture(autouse=True)
def _clear_stats_cache():
    gr._PULL_STATS_CACHE.clear()
    gr._PULL_STATS_FETCH_LOCKS.clear()
    yield
    gr._PULL_STATS_CACHE.clear()
    gr._PULL_STATS_FETCH_LOCKS.clear()


@pytest.fixture(autouse=True)
def _client():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"gitcode:{OWNER}/{REPO}",
    }
    yield TestClient(app)
    app.dependency_overrides.clear()


def _use_github():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"github:{OWNER}/{REPO}",
    }


def _use_gitlab():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "git_tester", "auth_type": "session_token",
        "agent_type": "vod", "user_id": 0, "session_key": "s1",
        "repo_key": f"gitlab:{OWNER}/{REPO}",
    }


def _install_upstream(monkeypatch, *, pull, files_pages, raise_on_files=False,
                      provider="gitcode"):
    calls = {"files": [], "pull": 0, "all": []}

    def _handler(method, url, token="", body=None):
        calls["all"].append((method, url.split("?")[0]))
        if "/files" in url or "/changes" in url:
            calls["files"].append(url)
            if raise_on_files:
                raise RuntimeError("upstream files exploded")
            page = 1
            if "page=" in url:
                page = int(url.split("page=")[1].split("&")[0])
            assert 1 <= page <= len(files_pages), \
                f"上游只备了 {len(files_pages)} 页，却请求 page={page}（翻页未在数据流结束时停止）"
            return files_pages[page - 1]
        calls["pull"] += 1
        return dict(pull)

    if provider == "github":
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._github_req", _handler)
    elif provider == "gitlab":
        import src.api.git_repo_api as gr
        import src.domains.runtime.vcs.providers.gitlab as gl
        monkeypatch.setattr(gl, "request", _handler)
        monkeypatch.setattr(gr, "_repo_token", lambda *a, **k: "tok")
    else:
        monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", _handler)
    return calls


def _file(name, additions, deletions):
    return {"filename": name, "status": "modified",
            "additions": additions, "deletions": deletions}



def test_pulls_files_gitcode_shape_is_wrapped(monkeypatch, _client):
    _install_upstream(
        monkeypatch,
        pull={},
        files_pages=[{"files": [_file("a.py", 1, 0), _file("b.py", 2, 3)],
                      "_pagination": {"changed_files": 2, "page": 1, "per_page": 100}}],
    )
    r = _client.get(f"{BASE}/pulls/9/files")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"files", "_pagination"}
    assert [f["filename"] for f in body["files"]] == ["a.py", "b.py"]
    assert body["_pagination"]["changed_files"] == 2


def test_pulls_files_github_list_is_wrapped(monkeypatch, _client):
    _use_github()
    _install_upstream(
        monkeypatch, provider="github", pull={},
        files_pages=[[_file("a.py", 1, 0), _file("b.py", 2, 3)]],
    )
    r = _client.get(f"{BASE}/pulls/9/files")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"files", "_pagination"}
    assert len(body["files"]) == 2
    assert body["_pagination"]["changed_files"] == 2


def test_pulls_files_empty_upstream_still_wrapped(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={}, files_pages=[[]])
    r = _client.get(f"{BASE}/pulls/9/files")
    assert r.status_code == 200
    assert r.json() == {"files": [], "_pagination": {"changed_files": 0,
                                                     "page": 1, "per_page": 100}}



def test_pull_get_backfills_stats_from_files(monkeypatch, _client):
    files = [{**_file("a.py", 3, 1), "patch": {"diff": "@@ -1 +1 @@\n+a"}},
             _file("b.py", 2, 4)]
    calls = _install_upstream(
        monkeypatch, pull={"number": 9, "title": "t"},
        files_pages=[{"files": files, "_pagination": {"changed_files": 2}}],
    )
    r = _client.get(f"{BASE}/pulls/9")
    assert r.status_code == 200
    body = r.json()
    assert body["changed_files"] == 2
    assert body["additions"] == 5
    assert body["deletions"] == 5
    assert body["merge_readiness"] is not None
    assert len(calls["files"]) == 1
    assert [(m, u.split("/pulls/9", 1)[-1]) for m, u in calls["all"]] == \
        [("GET", ""), ("GET", "/files")]


def test_pull_get_stats_equal_files_pagination(monkeypatch, _client):
    files = [_file("a.py", 3, 1), _file("b.py", 2, 4)]
    _install_upstream(
        monkeypatch, pull={"number": 9},
        files_pages=[{"files": files, "_pagination": {"changed_files": 2}}],
    )
    pull = _client.get(f"{BASE}/pulls/9").json()
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert pull["changed_files"] == listed["_pagination"]["changed_files"] == 2
    assert pull["additions"] == sum(f["additions"] for f in listed["files"])
    assert pull["deletions"] == sum(f["deletions"] for f in listed["files"])


def test_pull_get_pages_through_large_pr(monkeypatch, _client):
    page1 = [_file(f"f{i}.py", 1, 0) for i in range(100)]
    page2 = [_file(f"g{i}.py", 1, 0) for i in range(20)]
    calls = _install_upstream(monkeypatch, pull={"number": 9},
                              files_pages=[page1, page2])
    body = _client.get(f"{BASE}/pulls/9").json()
    assert body["changed_files"] == 120
    assert body["additions"] == 120
    assert body["deletions"] == 0
    assert len(calls["files"]) == 2


def test_pull_get_explicit_null_when_truncated_without_total(monkeypatch, _client):
    pages = [[_file(f"p{page}_{i}.py", 1, 0) for i in range(100)]
             for page in range(1, 21)]
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=pages)
    body = _client.get(f"{BASE}/pulls/9").json()
    assert body["changed_files"] is None
    assert body["additions"] is None
    assert body["deletions"] is None


def test_pull_get_files_failure_degrades_to_null(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=[[]],
                      raise_on_files=True)
    r = _client.get(f"{BASE}/pulls/9")
    assert r.status_code == 200
    body = r.json()
    assert body["changed_files"] is None
    assert body["additions"] is None
    assert body["deletions"] is None
    assert body["merge_readiness"] is not None


def test_pull_get_keeps_upstream_stats_without_extra_call(monkeypatch, _client):
    calls = _install_upstream(
        monkeypatch,
        pull={"number": 9, "changed_files": 7, "additions": 11, "deletions": 13},
        files_pages=[{"files": [_file("a.py", 1, 1)], "_pagination": {"changed_files": 1}}],
    )
    body = _client.get(f"{BASE}/pulls/9").json()
    assert (body["changed_files"], body["additions"], body["deletions"]) == (7, 11, 13)
    assert calls["files"] == []



def test_pull_get_unknown_upstream_shape_is_explicit_null(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=[{"ok": True}])
    body = _client.get(f"{BASE}/pulls/9").json()
    assert body["changed_files"] is None
    assert body["additions"] is None
    assert body["deletions"] is None
    assert body["merge_readiness"] is not None


def test_pulls_files_unknown_shape_total_is_null(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={}, files_pages=[{"ok": True}])
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert body["files"] == []
    assert body["_pagination"]["changed_files"] is None
    assert {"page", "per_page"} <= set(body["_pagination"])


def test_pull_get_unknown_shape_matches_files_endpoint(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=[{"number": 9, "additions": 4}])
    pull = _client.get(f"{BASE}/pulls/9").json()
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert pull["changed_files"] is None
    assert pull["changed_files"] == listed["_pagination"]["changed_files"]


def test_pull_get_gitlab_changes_dialect_unpacked(monkeypatch, _client):
    changes = [
        {"old_path": "a.py", "new_path": "a.py", "new_file": True,
         "diff": "@@ -0,0 +1 @@\n+a"},
        {"old_path": "b.py", "new_path": "c.py", "renamed_file": True, "diff": "@@ -1 +1 @@\n-b"},
    ]
    _use_gitlab()
    _install_upstream(monkeypatch, provider="gitlab", pull={"number": 9},
                      files_pages=[{"changes": changes}])
    pull = _client.get(f"{BASE}/pulls/9").json()
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert pull["changed_files"] == listed["_pagination"]["changed_files"] == 2
    assert [f["filename"] for f in listed["files"]] == ["a.py", "c.py"]
    assert [f["status"] for f in listed["files"]] == ["added", "renamed"]
    assert listed["files"][0]["patch"]["diff"] == "@@ -0,0 +1 @@\n+a"
    assert pull["additions"] is None
    assert pull["deletions"] is None



def test_pull_get_total_with_truncation_keeps_total_nulls_sums(monkeypatch, _client):
    pages = [{"files": [_file(f"p{page}_{i}.py", 1, 0) for i in range(100)],
              "_pagination": {"changed_files": 5000}} for page in range(1, 21)]
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=pages)
    body = _client.get(f"{BASE}/pulls/9").json()
    assert body["changed_files"] == 5000
    assert body["additions"] is None
    assert body["deletions"] is None


def test_pull_get_total_larger_than_short_page_nulls_sums(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={"number": 9},
                      files_pages=[{"files": [_file("a.py", 1, 1)],
                                    "_pagination": {"changed_files": 30}}])
    body = _client.get(f"{BASE}/pulls/9").json()
    assert body["changed_files"] == 30
    assert body["additions"] is None
    assert body["deletions"] is None


def test_pull_get_counts_items_without_filename(monkeypatch, _client):
    page = [{"path": "a.py", "additions": 1}, {"path": "b.py", "additions": 2}]
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=[page])
    body = _client.get(f"{BASE}/pulls/9").json()
    assert body["changed_files"] == 2
    assert body["additions"] == 3


def test_pulls_files_pagination_keys_stable(monkeypatch, _client):
    _install_upstream(
        monkeypatch, pull={},
        files_pages=[{"files": [_file("a.py", 1, 0)],
                      "_pagination": {"changed_files": 1, "total_pages": 3}}],
    )
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert body["_pagination"] == {"page": 1, "per_page": 100,
                                   "changed_files": 1, "total_pages": 3}



def _github_two_page_120():
    page1 = [_file(f"f{i}.py", 1, 0) for i in range(100)]
    page2 = [_file(f"g{i}.py", 1, 0) for i in range(20)]
    return [page1, page2]


def test_pulls_files_github_full_page_total_is_null(monkeypatch, _client):
    _use_github()
    pages = _github_two_page_120()
    _install_upstream(monkeypatch, provider="github", pull={}, files_pages=pages)
    body = _client.get(f"{BASE}/pulls/9/files").json()
    assert len(body["files"]) == 100
    assert body["_pagination"]["changed_files"] is None


def test_pulls_files_github_page_two_total_is_null(monkeypatch, _client):
    _use_github()
    pages = _github_two_page_120()
    _install_upstream(monkeypatch, provider="github", pull={}, files_pages=pages)
    body = _client.get(f"{BASE}/pulls/9/files?page=2").json()
    assert [f["filename"] for f in body["files"][:1]] == ["g0.py"]
    assert len(body["files"]) == 20
    assert body["_pagination"]["changed_files"] is None


def test_pull_get_github_paged_total_counts_through_pages(monkeypatch, _client):
    _use_github()
    calls = _install_upstream(monkeypatch, provider="github", pull={"number": 9},
                              files_pages=_github_two_page_120())
    pull = _client.get(f"{BASE}/pulls/9").json()
    get_calls = len(calls["files"])
    first = _client.get(f"{BASE}/pulls/9/files").json()
    assert pull["changed_files"] == 120
    assert pull["additions"] == 120
    assert first["_pagination"]["changed_files"] is None
    assert get_calls == 2


def test_pulls_files_gitcode_page_two_keeps_upstream_total(monkeypatch, _client):
    page1 = {"files": [_file(f"f{i}.py", 1, 0) for i in range(100)],
             "_pagination": {"changed_files": 120}}
    page2 = {"files": [_file(f"g{i}.py", 1, 0) for i in range(20)],
             "_pagination": {"changed_files": 120}}
    _install_upstream(monkeypatch, pull={"number": 9}, files_pages=[page1, page2])
    pull = _client.get(f"{BASE}/pulls/9").json()
    first = _client.get(f"{BASE}/pulls/9/files").json()
    second = _client.get(f"{BASE}/pulls/9/files?page=2").json()
    assert pull["changed_files"] == 120
    assert first["_pagination"]["changed_files"] == 120
    assert second["_pagination"]["changed_files"] == 120



def test_pull_get_gitlab_overflow_total_is_null(monkeypatch, _client):
    changes = [{"old_path": f"f{i}.py", "new_path": f"f{i}.py",
                "diff": "@@ -1 +1 @@\n+x"} for i in range(3)]
    _use_gitlab()
    _install_upstream(monkeypatch, provider="gitlab", pull={"number": 9},
                      files_pages=[{"changes": changes, "overflow": True}])
    pull = _client.get(f"{BASE}/pulls/9").json()
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert pull["changed_files"] is None
    assert pull["additions"] is None
    assert pull["deletions"] is None
    assert len(listed["files"]) == 3
    assert listed["_pagination"]["changed_files"] is None


def test_pull_get_gitlab_no_overflow_counts_as_total(monkeypatch, _client):
    changes = [{"old_path": "a.py", "new_path": "a.py", "diff": "@@ -1 +1 @@\n+a"},
               {"old_path": "b.py", "new_path": "b.py", "diff": "@@ -1 +1 @@\n+b"}]
    _use_gitlab()
    _install_upstream(monkeypatch, provider="gitlab", pull={"number": 9},
                      files_pages=[{"changes": changes, "overflow": False}])
    pull = _client.get(f"{BASE}/pulls/9").json()
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert pull["changed_files"] == listed["_pagination"]["changed_files"] == 2



@pytest.mark.parametrize("pages,pull_body,provider", [
    ([{"files": [_file("a.py", 1, 1)], "_pagination": {"changed_files": 1}}], {"number": 9},
     "gitcode"),
    ([[_file("a.py", 1, 1)]], {"number": 9}, "gitcode"),
    ([{"changes": [{"old_path": "a.py", "new_path": "a.py",
                    "diff": "@@ -0,0 +1 @@\n+a"}]}], {"number": 9}, "gitlab"),
])
def test_ac1_equation_holds_whenever_files_reports_a_total(monkeypatch, _client, pages, pull_body,
                                                           provider):
    if provider == "gitlab":
        _use_gitlab()
    _install_upstream(monkeypatch, pull=pull_body, files_pages=pages, provider=provider)
    pull = _client.get(f"{BASE}/pulls/9").json()
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert listed["_pagination"]["changed_files"] is not None
    assert pull["changed_files"] == listed["_pagination"]["changed_files"]


def test_pull_get_unpaginated_provider_is_one_call(monkeypatch, _client):
    files = [_file(f"p{i}.py", 1, 0) for i in range(205)]
    calls = _install_upstream(monkeypatch, pull={"number": 9}, files_pages=[files])
    body = _client.get(f"{BASE}/pulls/9").json()
    assert (body["changed_files"], body["additions"], body["deletions"]) == (205, 205, 0)
    assert len(calls["files"]) == 1, f"不应翻页，实际 {len(calls['files'])} 次 upstream 调用"
    listed = _client.get(f"{BASE}/pulls/9/files").json()
    assert listed["_pagination"]["changed_files"] == 205
    assert len(listed["files"]) == 205


def test_pull_get_repeated_page_ends_stream(monkeypatch, _client):
    files = [_file(f"q{i}.py", 2, 1) for i in range(100)]
    calls = _install_upstream(monkeypatch, pull={"number": 9},
                              files_pages=[files, files])
    body = _client.get(f"{BASE}/pulls/9").json()
    assert (body["changed_files"], body["additions"], body["deletions"]) == (100, 200, 100)
    assert len(calls["files"]) == 2, "满页需要再探一页，但不得翻满页数封顶"


def test_pull_get_backfill_cached_per_head(monkeypatch, _client):
    pull = {"number": 9, "head": {"sha": "abc123"}}
    calls = _install_upstream(monkeypatch, pull=pull, files_pages=[[_file("a.py", 1, 1)]])
    first = _client.get(f"{BASE}/pulls/9").json()
    second = _client.get(f"{BASE}/pulls/9").json()
    assert len(calls["files"]) == 1, f"应命中缓存，实际 {len(calls['files'])} 次上游调用"
    assert (first["changed_files"], second["changed_files"]) == (1, 1)


def test_pull_get_backfill_cache_follows_head(monkeypatch, _client):
    first = _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "aaa"}},
                              files_pages=[[_file("a.py", 1, 0)]])
    assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] == 1
    second = _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "bbb"}},
                               files_pages=[[_file("a.py", 1, 0), _file("b.py", 2, 0)]])
    assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] == 2
    assert len(first["files"]) == 1 and len(second["files"]) == 1


def test_pull_get_backfill_failure_uses_short_negative_ttl(monkeypatch, _client):
    calls = _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "abc"}},
                              files_pages=[[]], raise_on_files=True)
    for _ in range(2):
        assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] is None
    assert len(calls["files"]) == 1, "负缓存期内第二次必须短路，不再回源"

    gr._PULL_STATS_CACHE.clear()
    monkeypatch.setenv("GRAPE_PULL_STATS_FAIL_TTL_S", "0")
    calls2 = _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "abc"}},
                               files_pages=[[]], raise_on_files=True)
    for _ in range(2):
        assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] is None
    assert len(calls2["files"]) == 2, "关掉负缓存后应逐次重试"


def _use_chat(uid, username):
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": uid, "username": username, "auth_type": "session_token",
        "agent_type": "chat", "user_id": uid, "session_key": "s1",
        "repo_key": f"gitcode:{OWNER}/{REPO}",
    }


def test_stats_cache_key_buckets_by_read_scope_and_normalizes_case():
    detail = {"head": {"sha": "abc"}}
    bot = {"agent_type": "vod", "id": 0}
    assert (gr._pull_stats_cache_key("O", "Repo", 1, "gitcode", detail, bot)
            == gr._pull_stats_cache_key("o", "repo", 1, "gitcode", detail, bot)), \
        "owner/repo 必须 lower() 归一，与 _issues_cache_key 同口径"
    assert gr._pull_stats_cache_key("o", "r", 1, "gitcode", detail, bot).endswith(":bot")
    u1 = gr._pull_stats_cache_key("o", "r", 1, "gitcode", detail,
                                  {"agent_type": "chat", "id": 1, "username": "a"})
    u2 = gr._pull_stats_cache_key("o", "r", 1, "gitcode", detail,
                                  {"agent_type": "chat", "id": 2, "username": "b"})
    assert u1 != u2 and u1.endswith(":chat:1:a")
    assert gr._pull_stats_cache_key("o", "r", 1, "gitcode", {"head": {}}, bot) == "", \
        "拿不到 head sha 不得缓存（否则可能拿别的版本的数字充数）"


def test_backfill_cache_does_not_cross_chat_users(monkeypatch, _client):
    _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "abc"}},
                      files_pages=[[_file("a.py", 1, 1)]])
    calls = _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "abc"}},
                              files_pages=[[_file("a.py", 1, 1)]])
    _use_chat(1, "alice")
    assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] == 1
    _use_chat(2, "bob")
    assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] == 1
    assert len(calls["files"]) == 2, "两个 chat 用户必须各打一次上游"
    _use_chat(2, "bob")
    _client.get(f"{BASE}/pulls/9")
    assert len(calls["files"]) == 2, "同一 chat 用户第二次应命中"


def test_cache_disabled_when_ttl_zero(monkeypatch, _client):
    monkeypatch.setenv("GRAPE_PULL_STATS_CACHE_TTL_S", "0")
    calls = _install_upstream(monkeypatch, pull={"number": 9, "head": {"sha": "abc"}},
                              files_pages=[[_file("a.py", 1, 1)]])
    for _ in range(2):
        assert _client.get(f"{BASE}/pulls/9").json()["changed_files"] == 1
    assert len(calls["files"]) == 2
    assert gr._PULL_STATS_CACHE == {}, "TTL=0 时不应写入任何缓存条目"


def test_cache_read_write_is_thread_safe(monkeypatch):
    import threading
    monkeypatch.setattr(gr, "_PULL_STATS_CACHE_MAX", 4)
    errors = []

    def worker(i):
        try:
            for j in range(200):
                key = f"k{(i * j) % 11}"
                gr._pull_stats_cache_put(key, {"changed_files": 1, "additions": 1, "deletions": 0})
                gr._pull_stats_cached(key)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors, f"并发读写抛错：{errors[:2]}"


def test_concurrent_cold_start_single_flight(monkeypatch):
    import threading
    import time as _time

    calls = {"n": 0}
    guard = threading.Lock()

    def slow_fetch(owner, repo, number, p, token):
        with guard:
            calls["n"] += 1
        _time.sleep(0.05)
        return {"changed_files": 3, "additions": 4, "deletions": 1}

    monkeypatch.setattr(gr, "_pull_stats_from_files", slow_fetch)
    monkeypatch.setattr(gr, "_repo_token", lambda *a, **k: "tok")
    detail = {"number": 7, "head": {"sha": "cold-start"}}
    out: list = []
    threads = [threading.Thread(target=lambda: out.append(
        gr._backfill_pull_stats(dict(detail), "o", "r", 7, {"agent_type": "vod"}, "gitcode")))
        for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert calls["n"] == 1, f"single-flight 失效：8 个并发请求回源了 {calls['n']} 次"
    assert len(out) == 8 and all(o["changed_files"] == 3 for o in out)


def test_concurrent_cold_start_failure_does_not_serialize(monkeypatch):
    import threading
    import time as _time

    calls = {"n": 0}
    guard = threading.Lock()

    def failing_fetch(owner, repo, number, p, token):
        with guard:
            calls["n"] += 1
        _time.sleep(0.2)
        raise RuntimeError("upstream down")

    monkeypatch.setattr(gr, "_pull_stats_from_files", failing_fetch)
    monkeypatch.setattr(gr, "_repo_token", lambda *a, **k: "tok")
    detail = {"number": 7, "head": {"sha": "fail-cold"}}
    out: list = []

    def call():
        out.append(gr._backfill_pull_stats(dict(detail), "o", "r", 7, {"agent_type": "vod"}, "gitcode"))

    t0 = _time.monotonic()
    threads = [threading.Thread(target=call) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    wall = _time.monotonic() - t0

    assert calls["n"] == 1, f"失败路径 single-flight 失效：{calls['n']} 次回源"
    assert wall < 0.6, f"8 个并发被串成 {wall:.2f}s（单次回源 0.2s）"
    assert len(out) == 8 and all(o["changed_files"] is None for o in out)


def test_fetch_lock_table_evicts_per_key(monkeypatch):
    monkeypatch.setenv("GRAPE_PULL_STATS_FETCH_LOCKS_MAX", "3")
    locks = [gr._pull_stats_fetch_lock(f"k{i}") for i in range(3)]
    assert len(gr._PULL_STATS_FETCH_LOCKS) == 3
    gr._pull_stats_fetch_lock("k3")
    assert len(gr._PULL_STATS_FETCH_LOCKS) == 3, "超限必须先淘汰再插入"
    assert "k0" not in gr._PULL_STATS_FETCH_LOCKS, "应淘汰最老键"
    assert gr._pull_stats_fetch_lock("k2") is locks[2], "未被淘汰的键必须复用原锁（single-flight 不失效）"


def test_negative_cache_does_not_overwrite_complete_entry():
    key = "t:o/r#1@sha:bot"
    gr._pull_stats_cache_put(key, {"changed_files": 3, "additions": 4, "deletions": 1})
    gr._pull_stats_fail_put(key, {k: None for k in gr._PULL_STAT_FIELDS})
    assert gr._pull_stats_cached(key) == {"changed_files": 3, "additions": 4, "deletions": 1}, \
        "失败方不得把已写成的完整答案覆盖成全 null"


def test_evicted_inflight_lock_does_not_let_failure_erase_success(monkeypatch):
    monkeypatch.setenv("GRAPE_PULL_STATS_FETCH_LOCKS_MAX", "1")
    detail = {"head": {"sha": "dup"}}
    key = gr._pull_stats_cache_key("o", "r", 7, "gitcode", detail, {"agent_type": "vod"})
    lock1 = gr._pull_stats_fetch_lock(key)
    gr._pull_stats_fetch_lock("other-key")
    lock2 = gr._pull_stats_fetch_lock(key)
    assert lock1 is not lock2, "夹具失效：淘汰后必须拿到新锁才能复现双锁"

    gr._pull_stats_cache_put(key, {"changed_files": 2, "additions": 1, "deletions": 1})
    with lock2:
        gr._pull_stats_fail_put(key, {k: None for k in gr._PULL_STAT_FIELDS})
    assert gr._pull_stats_cached(key) == {"changed_files": 2, "additions": 1, "deletions": 1}, \
        "一败一成并发后缓存被降级成 null（负缓存覆盖了正向答案）"


def test_negative_guard_only_blocks_unexpired_complete_entry():
    key = "t:o/r#2@sha:bot"
    complete = {"changed_files": 1, "additions": 2, "deletions": 3}
    neg = {k: None for k in gr._PULL_STAT_FIELDS}
    assert gr._pull_stats_cache_store(key, complete, 60) is True
    assert gr._pull_stats_cache_store(key, neg, 15, keep_complete=True) is False
    gr._PULL_STATS_CACHE[key] = (dict(complete), 0.0)
    assert gr._pull_stats_cache_store(key, neg, 15, keep_complete=True) is True
    assert gr._pull_stats_cached(key) == neg

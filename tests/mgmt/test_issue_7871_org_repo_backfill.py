import os
import urllib.parse
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parent.parent.parent
os.environ.setdefault("DEVOPS_DB_PATH", str(SRC_DIR / "data" / "test_sessions.db"))
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")


def _install_fake_gitcode(monkeypatch, *, login, user_repos, orgs,
                          org_pages=None, org_errors=None, user_repos_error=None,
                          orgs_error=None):
    org_pages = org_pages or {}
    org_errors = org_errors or {}
    calls = []

    def fake_req(method, url, token="", body=None, with_headers=False):
        parsed = urllib.parse.urlparse(url)
        q = urllib.parse.parse_qs(parsed.query)
        page = int((q.get("page") or ["1"])[0])
        per_page = int((q.get("per_page") or ["100"])[0])
        calls.append({"url": url, "token": token, "page": page, "per_page": per_page})

        if parsed.path.endswith("/user"):
            payload = {"login": login}
            return (payload, {}) if with_headers else payload

        if parsed.path.endswith("/user/repos"):
            if user_repos_error is not None:
                raise user_repos_error
            start = (page - 1) * per_page
            payload = list(user_repos[start:start + per_page])
            headers = {"total_count": str(len(user_repos))}
            return (payload, headers) if with_headers else payload

        if parsed.path.endswith(f"/users/{login}/orgs"):
            if orgs_error is not None:
                raise orgs_error
            return list(orgs)

        if "/orgs/" in parsed.path and parsed.path.endswith("/repos"):
            owner = parsed.path.split("/orgs/", 1)[1].split("/", 1)[0]
            if owner in org_errors:
                raise org_errors[owner]
            pages = org_pages.get(owner) or {}
            items = pages.get(page, [])
            return {"items": list(items), "page": page, "per_page": per_page,
                    "total": pages.get("_total", 0)}

        raise AssertionError(f"unexpected upstream request: {method} {url}")

    monkeypatch.setattr("src.domains.mgmt.user.repo_manager._req", fake_req)
    return calls


def _repo(full_name, admin=None):
    item = {"full_name": full_name, "name": full_name.split("/", 1)[1],
            "owner": {"login": full_name.split("/", 1)[0]}}
    if admin is not None:
        item["permission"] = {"pull": True, "push": bool(admin), "admin": bool(admin)}
    return item


def _repo_with_permission(full_name, permission):
    item = {"full_name": full_name, "name": full_name.split("/", 1)[1],
            "owner": {"login": full_name.split("/", 1)[0]}}
    if permission is not None:
        item["permission"] = permission
    return item


def test_org_repo_backfill_unions_and_keeps_user_repo_priority(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    user_repos = [
        _repo("orgx/shared", admin=True),
        _repo("me/personal", admin=True),
    ]
    org_repos = [
        _repo("orgx/shared", admin=False),
        _repo("orgx/transferred", admin=True),
        _repo("orgx/no-permission"),
        _repo_with_permission("orgx/explicit-no-pull",
                              {"pull": False, "push": False, "admin": False}),
        _repo_with_permission("orgx/non-dict-permission", "unknown-shape"),
    ]
    _install_fake_gitcode(
        monkeypatch, login="me", user_repos=user_repos,
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: org_repos}},
    )

    result = fetch_repos_with_role("tok")

    by_name = {r["full_name"]: r for r in result}
    assert set(by_name) == {
        "me/personal", "orgx/shared", "orgx/transferred",
        "orgx/no-permission", "orgx/non-dict-permission",
    }
    assert "orgx/explicit-no-pull" not in by_name
    assert len(result) == 5
    assert by_name["orgx/shared"]["is_admin"] is True
    assert by_name["orgx/transferred"]["is_admin"] is True
    assert by_name["orgx/transferred"]["owner"] == "orgx"
    assert by_name["orgx/transferred"]["name"] == "transferred"
    assert by_name["orgx/no-permission"]["is_admin"] is False
    assert by_name["orgx/non-dict-permission"]["is_admin"] is False


def test_org_discovery_failure_degrades_to_user_repos(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        orgs_error=RuntimeError("GitCode API GET /users/me/orgs failed (403): forbidden"),
    )

    result = fetch_repos_with_role("tok")

    assert [r["full_name"] for r in result] == ["me/personal"]


def test_single_org_failure_does_not_drop_other_orgs_or_user_repos(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "broken"}, {"login": "healthy"}],
        org_errors={"broken": RuntimeError("429 rate limited")},
        org_pages={"healthy": {1: [_repo("healthy/repo", admin=True)]}},
    )

    result = fetch_repos_with_role("tok")

    assert {r["full_name"] for r in result} == {"me/personal", "healthy/repo"}


def test_user_repos_failure_still_raises_and_does_not_run_org_stage(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    calls = _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[],
        orgs=[{"login": "orgx"}],
        user_repos_error=RuntimeError("GitCode API GET /user/repos failed (401): unauthorized"),
    )

    with pytest.raises(RuntimeError, match="401"):
        fetch_repos_with_role("tok")
    assert not any("/orgs/" in c["url"] for c in calls)


def test_org_backfill_enforces_org_and_page_limits(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    orgs = [{"login": f"org{i}"} for i in range(25)]
    org_pages = {}
    for i in range(25):
        pages = {}
        for page in range(1, 12):
            pages[page] = [_repo(f"org{i}/repo{page}-{j}") for j in range(100)]
        org_pages[f"org{i}"] = pages
    calls = _install_fake_gitcode(
        monkeypatch, login="me", user_repos=[], orgs=orgs, org_pages=org_pages,
    )

    result = fetch_repos_with_role("tok")

    org_calls = [c for c in calls if "/orgs/" in c["url"]]
    requested_orgs = {c["url"].split("/orgs/", 1)[1].split("/", 1)[0] for c in org_calls}
    assert len(requested_orgs) == 20
    assert "org0" in requested_orgs and "org19" in requested_orgs and "org20" not in requested_orgs
    assert max(c["page"] for c in org_calls) == 10
    assert len(result) == 20 * 1000


def test_non_member_org_repos_are_not_fetched(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    calls = _install_fake_gitcode(
        monkeypatch, login="member",
        user_repos=[_repo("member/own", admin=True)],
        orgs=[{"login": "only-joined"}],
        org_pages={
            "only-joined": {1: [_repo("only-joined/visible", admin=False)]},
            "other-org": {1: [_repo("other-org/secret", admin=True)]},
        },
    )

    result = fetch_repos_with_role("tok")

    assert {r["full_name"] for r in result} == {"member/own", "only-joined/visible"}
    assert not any("/orgs/other-org/" in c["url"] for c in calls)
    org_calls = [c for c in calls if "/orgs/" in c["url"]]
    assert org_calls and all(c["token"] == "tok" for c in org_calls)


def test_org_backfill_reuses_user_login_for_org_discovery(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    calls = _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: [_repo("orgx/repo", admin=True)]}},
    )

    fetch_repos_with_role("tok")

    assert len([c for c in calls if c["url"].endswith("/user")]) == 1


def test_org_backfill_continues_past_short_page_when_total_reports_more(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    calls = _install_fake_gitcode(
        monkeypatch, login="me", user_repos=[],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {
            1: [_repo("orgx/a"), _repo("orgx/b")],
            2: [_repo("orgx/c"), _repo("orgx/d"), _repo("orgx/e")],
            "_total": 5,
        }},
    )

    result = fetch_repos_with_role("tok")

    assert {r["full_name"] for r in result} == {
        "orgx/a", "orgx/b", "orgx/c", "orgx/d", "orgx/e"}
    org_pages = [c["page"] for c in calls if "/orgs/orgx/repos" in c["url"]]
    assert org_pages == [1, 2]


def test_org_backfill_warns_when_total_not_fully_fetched(monkeypatch, caplog):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    _install_fake_gitcode(
        monkeypatch, login="me", user_repos=[],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: [_repo("orgx/a"), _repo("orgx/b")], "_total": 5}},
    )

    with caplog.at_level("WARNING"):
        result = fetch_repos_with_role("tok")

    assert {r["full_name"] for r in result} == {"orgx/a", "orgx/b"}
    assert "incomplete" in caplog.text and "truncated=true" in caplog.text


def test_org_backfill_warns_on_page_limit_truncation(monkeypatch, caplog):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    monkeypatch.setenv("USER_REPO_ORG_BACKFILL_MAX_PAGES", "1")
    _install_fake_gitcode(
        monkeypatch, login="me", user_repos=[],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {
            1: [_repo(f"orgx/r{i}") for i in range(100)],
            "_total": 300,
        }},
    )

    with caplog.at_level("WARNING"):
        fetch_repos_with_role("tok")

    assert "page limit reached" in caplog.text and "truncated=true" in caplog.text


def test_org_backfill_stops_at_stage_deadline_with_warning(monkeypatch, caplog):
    from src.domains.mgmt.user import repo_manager
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    class _FakeTime:
        values = iter([0.0, 5.0, 5.0])

        @classmethod
        def monotonic(cls):
            return next(cls.values, 5.0)

    monkeypatch.setenv("USER_REPO_ORG_BACKFILL_DEADLINE", "1.0")
    monkeypatch.setattr(repo_manager, "time", _FakeTime)
    calls = _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: [_repo("orgx/repo", admin=True)]}},
    )

    with caplog.at_level("WARNING"):
        result = fetch_repos_with_role("tok")

    assert [r["full_name"] for r in result] == ["me/personal"]
    assert not any("/orgs/" in c["url"] for c in calls)
    assert "deadline reached" in caplog.text


def test_org_backfill_reports_degraded_status_on_org_discovery_failure(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        orgs_error=RuntimeError("403 forbidden"),
    )

    result, status = fetch_repos_with_role("tok", with_status=True)

    assert isinstance(result, list)
    assert [r["full_name"] for r in result] == ["me/personal"]
    assert status["degraded"] is True
    assert status["reasons"]


def test_org_backfill_reports_degraded_status_on_deadline(monkeypatch):
    from src.domains.mgmt.user import repo_manager
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    class _FakeTime:
        values = iter([0.0, 5.0, 5.0])

        @classmethod
        def monotonic(cls):
            return next(cls.values, 5.0)

    monkeypatch.setenv("USER_REPO_ORG_BACKFILL_DEADLINE", "1.0")
    monkeypatch.setattr(repo_manager, "time", _FakeTime)
    _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: [_repo("orgx/repo", admin=True)]}},
    )

    result, status = fetch_repos_with_role("tok", with_status=True)

    assert [r["full_name"] for r in result] == ["me/personal"]
    assert status["degraded"] is True
    assert any("deadline" in r for r in status["reasons"])


def test_org_backfill_reports_degraded_status_on_page_limit(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    monkeypatch.setenv("USER_REPO_ORG_BACKFILL_MAX_PAGES", "1")
    _install_fake_gitcode(
        monkeypatch, login="me", user_repos=[],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {
            1: [_repo(f"orgx/r{i}") for i in range(100)],
            "_total": 300,
        }},
    )

    _result, status = fetch_repos_with_role("tok", with_status=True)

    assert status["degraded"] is True
    assert any("page_limit" in r for r in status["reasons"])


def test_org_backfill_reports_degraded_status_when_total_not_fetched(monkeypatch):
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    _install_fake_gitcode(
        monkeypatch, login="me", user_repos=[],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: [_repo("orgx/a"), _repo("orgx/b")], "_total": 5}},
    )

    _result, status = fetch_repos_with_role("tok", with_status=True)

    assert status["degraded"] is True
    assert any("incomplete" in r for r in status["reasons"])


def test_org_backfill_reports_degraded_status_when_orgs_not_list(monkeypatch):
    from src.domains.mgmt.user import repo_manager
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[],
    )
    monkeypatch.setattr(repo_manager, "fetch_user_orgs", lambda *a, **k: {"unexpected": "dict"})

    result, status = fetch_repos_with_role("tok", with_status=True)

    assert [r["full_name"] for r in result] == ["me/personal"]
    assert status["degraded"] is True
    assert any("orgs_not_list" in r for r in status["reasons"])


def _setup_fake_user_repos_db(tmp_path, monkeypatch, rows):
    import sqlite3
    import threading

    import src.domains.mgmt.user.db as udb

    ddl = """
    CREATE TABLE user_repos (
      user_id TEXT NOT NULL, repo_key TEXT NOT NULL, owner TEXT, name TEXT, description TEXT,
      role TEXT, is_admin INTEGER DEFAULT 0, is_join INTEGER DEFAULT 0, synced_at TEXT,
      created_at TEXT, PRIMARY KEY (user_id, repo_key)
    )
    """
    conn = sqlite3.connect(tmp_path / "repos_cache.db")
    conn.execute(ddl)
    conn.executemany(
        "INSERT INTO user_repos (user_id, repo_key, owner, name, is_admin) VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()

    class _FakeDB:
        def cursor(self):
            return conn.cursor()

        def commit(self):
            conn.commit()

    fake = _FakeDB()
    monkeypatch.setattr(udb, "db", fake, raising=False)
    monkeypatch.setattr(udb, "_mg_db", fake, raising=False)
    monkeypatch.setattr(udb, "db_lock", threading.RLock(), raising=False)
    monkeypatch.setattr(
        "src.domains.mgmt.user.repo_platform_binding.declared_platform_providers",
        lambda uid: [],
    )
    return conn


def test_degraded_org_backfill_preserves_existing_gitcode_cache_rows(tmp_path, monkeypatch):
    """组织补拉降级时，不得删除/覆盖既有 user_repos 中的 gitcode 缓存行。"""
    from src.domains.mgmt.routes import repos as routes
    import src.domains.mgmt.user.db as udb

    conn = _setup_fake_user_repos_db(
        tmp_path, monkeypatch,
        [("33", "gitcode:orgx/legacy", "orgx", "legacy", 1),
         ("33", "gitcode:orgx/org-only", "orgx", "org-only", 0)],
    )
    cached_rows = [
        {"repo_key": "gitcode:orgx/legacy", "full_name": "orgx/legacy",
         "owner": "orgx", "name": "legacy", "is_admin": True, "is_join": False},
        {"repo_key": "gitcode:orgx/org-only", "full_name": "orgx/org-only",
         "owner": "orgx", "name": "org-only", "is_admin": False, "is_join": False},
    ]
    monkeypatch.setattr(udb, "get_user_repos", lambda uid, org_id="": list(cached_rows))
    monkeypatch.setattr(routes, "with_oauth_token", lambda user, provider, fn: fn("tok"))
    monkeypatch.setattr(routes, "_start_stale_probe_async", lambda *a, **k: None)

    _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        orgs_error=RuntimeError("403 forbidden"),
    )

    routes._refresh_member_repos_cache({"id": 33, "username": "u"}, ["gitcode"])

    keys = {r[0] for r in conn.execute(
        "SELECT repo_key FROM user_repos WHERE user_id='33'")}
    assert keys == {"gitcode:orgx/legacy", "gitcode:orgx/org-only"}, keys


def test_org_backfill_deadline_counts_time_spent_before_org_stage(monkeypatch, caplog):
    """deadline 起算点须前移到 /user/repos 拉取之前（已用时间计入预算）。"""
    from src.domains.mgmt.user import repo_manager
    from src.domains.mgmt.user.repo_manager import fetch_repos_with_role

    class _Clock:
        now = 0.0

    clock = _Clock()

    class _FakeTime:
        @classmethod
        def monotonic(cls):
            return clock.now

    monkeypatch.setenv("USER_REPO_ORG_BACKFILL_DEADLINE", "5.0")
    monkeypatch.setattr(repo_manager, "time", _FakeTime)
    calls = _install_fake_gitcode(
        monkeypatch, login="me",
        user_repos=[_repo("me/personal", admin=True)],
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: [_repo("orgx/repo", admin=True)]}},
    )
    _orig_req = repo_manager._req

    def _slow_req(method, url, token="", body=None, with_headers=False):
        if "/user/repos" in url:
            # /user/repos 阶段已耗掉 10s，超过 5s 阶段预算
            clock.now = 10.0
        return _orig_req(method, url, token, body=body, with_headers=with_headers)

    monkeypatch.setattr(repo_manager, "_req", _slow_req)

    with caplog.at_level("WARNING"):
        result = fetch_repos_with_role("tok")

    assert [r["full_name"] for r in result] == ["me/personal"]
    assert not any("/orgs/" in c["url"] for c in calls)
    assert "deadline reached" in caplog.text
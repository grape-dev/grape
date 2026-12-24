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
    ]
    _install_fake_gitcode(
        monkeypatch, login="me", user_repos=user_repos,
        orgs=[{"login": "orgx"}],
        org_pages={"orgx": {1: org_repos}},
    )

    result = fetch_repos_with_role("tok")

    by_name = {r["full_name"]: r for r in result}
    assert set(by_name) == {"me/personal", "orgx/shared", "orgx/transferred", "orgx/no-permission"}
    assert len(result) == 4
    assert by_name["orgx/shared"]["is_admin"] is True
    assert by_name["orgx/transferred"]["is_admin"] is True
    assert by_name["orgx/transferred"]["owner"] == "orgx"
    assert by_name["orgx/transferred"]["name"] == "transferred"
    assert by_name["orgx/no-permission"]["is_admin"] is False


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
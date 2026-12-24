from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _fake_repos(rows):
    return lambda uid: rows


def test_provider_resolved_from_user_repos_cache(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    monkeypatch.setattr(repos_route, "_repo_listable_providers",
                        lambda: {"gitcode", "gitee", "github", "gitlab"})
    from src.domains.mgmt.user import db as user_db

    monkeypatch.setattr(user_db, "get_user_repos",
                        _fake_repos([{"repo_key": "gitee:org-b/livefire-tpl-verify-1010"}]))

    assert repos_route._provider_from_user_repos(
        {"id": "33", "username": "account-a"}, "org-b/livefire-tpl-verify-1010") == "gitee"


def test_provider_cache_hint_requires_unique_hit(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    monkeypatch.setattr(repos_route, "_repo_listable_providers",
                        lambda: {"gitcode", "gitee"})
    from src.domains.mgmt.user import db as user_db

    monkeypatch.setattr(user_db, "get_user_repos",
                        _fake_repos([{"repo_key": "gitee:o/r"}, {"repo_key": "gitcode:o/r"}]))
    assert repos_route._provider_from_user_repos({"id": "33"}, "o/r") == ""


def test_provider_cache_hint_no_hit(monkeypatch):
    from src.domains.mgmt.routes import repos as repos_route

    monkeypatch.setattr(repos_route, "_repo_listable_providers", lambda: {"gitee"})
    from src.domains.mgmt.user import db as user_db

    monkeypatch.setattr(user_db, "get_user_repos", _fake_repos([{"repo_key": "gitee:o/r"}]))
    assert repos_route._provider_from_user_repos({"id": "33"}, "other/repo") == ""
    assert repos_route._provider_from_user_repos({"id": "33"}, "") == ""


def test_generic_fetch_fills_owner_from_gitee_namespace():
    from src.domains.mgmt.vcs import GenericVcsProvider

    class _Card:
        api_base = "https://gitee.com/api/v5"
        api_auth = "query_token"
        dialect = "gitee_v5"

    class _Prov(GenericVcsProvider):
        def __init__(self):
            self._card = _Card()

        def _http(self, method, path, token, data=None, form=False):
            if path.startswith("/user/repos"):
                return [
                    {"full_name": "group-a/innovation", "name": "innovation",
                     "namespace": {"path": "group-a"}, "permissions": {}},
                    {"name": "solo", "namespace": {"path": "org-b"}},
                ]
            return {}

        def get_user_login(self, token):
            return "org-b"

    rows = _Prov().fetch_repos_with_role("tok")
    assert rows[0]["owner"] == "group-a"
    assert rows[0]["is_admin"] is False
    assert rows[1]["owner"] == "org-b"
    assert rows[1]["is_admin"] is True
    assert rows[1]["full_name"] == "org-b/solo"

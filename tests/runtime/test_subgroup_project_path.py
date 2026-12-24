from __future__ import annotations

import pytest

from src.domains.runtime.vcs.api_client import VcsApiClient


@pytest.mark.parametrize(
    "owner,repo,expected",
    [
        ("org-a", "repo-a", "org-a%2Frepo-a"),
        ("group-a/sub-a", "repo-a", "group-a%2Fsub-a%2Frepo-a"),
        ("group-a/sub-a/sub-b", "repo-a", "group-a%2Fsub-a%2Fsub-b%2Frepo-a"),
        ("group a", "re po", "group%20a%2Fre%20po"),
    ],
)
def test_project_path_encodes_full_owner_repo(owner, repo, expected):
    c = VcsApiClient("gitlab", "t", owner, repo)
    assert c._project_path == expected


def test_no_bare_owner_slash_left_in_project_paths():
    import inspect

    from src.domains.runtime.vcs import api_client as mod

    src = inspect.getsource(mod)
    assert "{self.owner}%2F{self.repo}" not in src


def test_subgroup_path_is_used_for_branch_listing(monkeypatch):
    c = VcsApiClient("gitlab", "t", "group-a/sub-a", "repo-a")
    seen = {}

    def fake_request(method, path, *a, **k):
        seen["path"] = path
        return []

    monkeypatch.setattr(c, "_request", fake_request, raising=False)
    monkeypatch.setattr(c, "_card_request", fake_request, raising=False)
    try:
        c.list_branches()
    except Exception:
        pass
    assert "/projects/group-a%2Fsub-a%2Frepo-a" in seen.get("path", "")

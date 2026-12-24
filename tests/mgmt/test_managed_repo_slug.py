"""The managed repo slug follows repo_key, not the VCS display name.

A repository answers on a URL path. GitCode also reports a display name that a
project may carry after a rename, and that name is not an address: building
`/repos/{owner}/{repo_name}` from it misses the repository, and the stale-repo
probe reads the miss as a deleted repository. These tests hold the slug to
repo_key on the three paths that store or resolve it.
"""
import os
import sys

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402

RK = "gitcode:testorg/path-slug"
DISPLAY_NAME = "display-name"


class _Recorder:
    """Record the bare URL of every request; answer 200 with an empty body."""

    def __init__(self):
        self.urls = []

    def __call__(self, req, timeout=None):
        url = getattr(req, "full_url", str(req))
        self.urls.append(url.split("?access_token=", 1)[0].split("&access_token=", 1)[0])

        class _Resp:
            def read(self_inner):
                return b"[]"

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

        return _Resp()


class TestProbeSlug:

    def test_probe_addresses_the_repository_by_repo_key(self):
        from src.domains.mgmt.routes import repos as repos_mod

        rec = _Recorder()
        with patch.object(repos_mod, "user_db") as udb, \
                patch.object(repos_mod, "_probe_repo_token", return_value="tok"), \
                patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                      return_value={"username": "t"}), \
                patch("urllib.request.urlopen", side_effect=rec):
            udb.get_managed_repos.return_value = [{
                "repo_key": RK, "repo_owner": "testorg", "repo_name": DISPLAY_NAME,
                "webhook_id": 0}]
            repos_mod._probe_stale_repos(1)

        assert "https://gitcode.com/api/v5/repos/testorg/path-slug" in rec.urls
        assert not any(DISPLAY_NAME in url for url in rec.urls), rec.urls
        udb.remove_managed_repo.assert_not_called()


class TestMetadataRefresh:

    def test_refresh_persists_the_path_not_the_display_name(self):
        from src.domains.mgmt import managed_repo_metadata as meta

        meta.refreshed_at.clear()
        row = {"repo_key": RK, "repo_owner": "testorg", "repo_name": DISPLAY_NAME,
               "full_name": "testorg/path-slug"}
        info = {"id": 1, "name": DISPLAY_NAME, "full_name": "testorg/path-slug"}
        with patch("src.domains.runtime.public.VcsApiClient") as client, \
                patch("src.domains.mgmt.routes.repos._probe_repo_token", return_value="tok"), \
                patch("src.domains.mgmt.user.db.update_managed_repo_metadata",
                      return_value=True) as update:
            client.return_value.get_repo_info.return_value = info
            meta.refresh({"id": 1, "username": "t"}, [row])

        update.assert_called_once()
        assert update.call_args[0][2] == "path-slug", update.call_args[0]
        assert DISPLAY_NAME not in update.call_args[0]


class TestManagedRowStoresSlug:

    @pytest.fixture(scope="session", autouse=True)
    def _ensure_tables(self):
        from src.api import db_setup
        db_setup.init_database()

    def test_add_managed_repo_stores_the_path_slug(self):
        from src.domains.mgmt.user.db import add_managed_repo, get_all_managed_repos

        add_managed_repo(RK, "testorg", DISPLAY_NAME)
        row = next((r for r in get_all_managed_repos() if r.get("repo_key") == RK), None)
        assert row and row.get("repo_name") == "path-slug", row
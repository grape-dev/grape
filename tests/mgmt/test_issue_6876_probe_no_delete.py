"""A 404 never deletes a managed repository (Issue #6876).

VCS returns the same 404 for "repository deleted" and "this credential cannot
see it". The stale-repo probe used to read two such 404s as a delete signal and
cascade-clear the repository's issues, events, scenes, skills and workspace.
On 2026-12-15 that path removed 18 healthy repositories in one day, because the
probe cross-checked a display name instead of the path slug.

These tests pin the two properties that make that impossible:
- the cross-check addresses the same slug the first check used;
- no 404 outcome ever calls the cascade cleanup.
"""
import os
import sys
import urllib.error

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from unittest.mock import patch  # noqa: E402

RK = "gitcode:testorg/path-slug"
DISPLAY_NAME = "display-name"


def _http_404(req, timeout=None):
    url = getattr(req, "full_url", str(req))
    raise urllib.error.HTTPError(url, 404, "Not Found", None, None)


def _recorder_404(urls):
    def _call(req, timeout=None):
        url = getattr(req, "full_url", str(req))
        urls.append(url.split("?access_token=", 1)[0])
        return _http_404(req, timeout)
    return _call


def _run_probe(rows, urlopen_side_effect, bot_token="bot-token"):
    from src.domains.mgmt.routes import repos as repos_mod

    with patch.object(repos_mod, "user_db") as udb, \
            patch.object(repos_mod, "_probe_repo_token", return_value="user-token"), \
            patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                  return_value={"username": "t"}), \
            patch("src.kernel.token_resolver.TokenResolver") as resolver, \
            patch("src.domains.mgmt.vcs.create_provider"), \
            patch("urllib.request.urlopen", side_effect=urlopen_side_effect), \
            patch("src.kernel.repo_cleanup.cascade_cleanup_repo_data") as cascade:
        resolver.return_value.read_stored_token.return_value = bot_token
        udb.get_managed_repos.return_value = rows
        repos_mod._probe_stale_repos(1)
        return udb, cascade


def test_double_404_keeps_the_managed_row_and_never_cascades():
    urls = []
    rows = [{"repo_key": RK, "repo_owner": "testorg", "repo_name": DISPLAY_NAME,
             "webhook_id": 0}]
    udb, cascade = _run_probe(rows, _recorder_404(urls))

    cascade.assert_not_called()
    udb.remove_managed_repo.assert_not_called()
    assert "https://gitcode.com/api/v5/repos/testorg/path-slug" in urls
    assert not any(DISPLAY_NAME in u for u in urls), urls


def test_probe_only_addresses_the_slug():
    """Contract: every request goes to the repository path, never the display
    name. How many requests are made is an implementation detail."""
    urls = []
    rows = [{"repo_key": RK, "repo_owner": "testorg", "repo_name": DISPLAY_NAME,
             "webhook_id": 0}]
    _run_probe(rows, _recorder_404(urls))

    assert urls, "probe made no request"
    assert all(u.startswith("https://gitcode.com/api/v5/repos/testorg/path-slug")
               for u in urls), urls
    assert not any(DISPLAY_NAME in u for u in urls), urls


def test_repo_address_prefers_the_renamed_full_name():
    from src.domains.mgmt.routes.repos import _repo_address

    row = {"repo_key": "gitcode:oldorg/old-slug",
           "full_name": "neworg/new-slug", "repo_name": DISPLAY_NAME}
    assert _repo_address(row) == ("gitcode", "neworg", "new-slug")

    row2 = {"repo_key": RK, "repo_name": DISPLAY_NAME}
    assert _repo_address(row2) == ("gitcode", "testorg", "path-slug")


def test_metadata_refresh_repairs_a_display_name_without_remote_call():
    from src.domains.mgmt import managed_repo_metadata as meta

    meta.refreshed_at.clear()
    row = {"repo_key": RK, "repo_name": DISPLAY_NAME}
    with patch("src.domains.mgmt.user.db.update_managed_repo_metadata",
               return_value=True) as update:
        meta.refresh({"id": 1, "username": ""}, [row])

    update.assert_called_once()
    _key, _owner, _slug, _full = update.call_args.args
    assert (_key, _owner, _slug, _full) == (RK, "testorg", "path-slug",
                                           "testorg/path-slug"), update.call_args.args
    assert row["repo_name"] == "path-slug"


def test_metadata_repair_does_not_claim_success_when_the_write_misses():
    from src.domains.mgmt import managed_repo_metadata as meta

    meta.refreshed_at.clear()
    row = {"repo_key": RK, "repo_name": DISPLAY_NAME}
    with patch("src.domains.mgmt.user.db.update_managed_repo_metadata",
               return_value=False), \
            patch.object(meta.log, "info") as info:
        meta.refresh({"id": 1, "username": ""}, [row])

    assert row["repo_name"] == DISPLAY_NAME  # memory row untouched
    info.assert_not_called()


class _Route:
    """urlopen stub: match bare URL -> (status, body); records every URL."""

    def __init__(self, routes):
        self.routes = routes
        self.urls = []

    def __call__(self, req, timeout=None):
        import json
        url = getattr(req, "full_url", str(req))
        bare = url.split("?access_token=", 1)[0]
        self.urls.append(bare)
        if bare not in self.routes:
            raise AssertionError(f"unexpected url: {bare}")
        code, body = self.routes[bare]
        if code != 200:
            raise urllib.error.HTTPError(url, code, "err", None, None)
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()

        class _Resp:
            def read(self_inner):
                return payload

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

        return _Resp()


def test_missing_hook_marks_pending_repair_without_deleting():
    from src.domains.mgmt.routes import repos as repos_mod
    from unittest.mock import patch, ANY

    repo = "https://gitcode.com/api/v5/repos/testorg/path-slug"
    route = _Route({repo: (200, {}), repo + "/hooks": (200, [{"id": 111}])})
    rows = [{"repo_key": RK, "repo_name": DISPLAY_NAME, "webhook_id": 999,
             "full_name": "testorg/path-slug"}]
    with patch.object(repos_mod, "user_db") as udb, \
            patch.object(repos_mod, "_probe_repo_token", return_value="tok"), \
            patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                  return_value={"username": "t"}), \
            patch("urllib.request.urlopen", side_effect=route), \
            patch("src.kernel.repo_cleanup.cascade_cleanup_repo_data") as cascade:
        udb.get_managed_repos.return_value = rows
        repos_mod._probe_stale_repos(1)

    cascade.assert_not_called()
    udb.remove_managed_repo.assert_not_called()
    udb.set_host_status.assert_called_once_with(RK, "webhook_missing", "create_webhook", ANY)


def test_hooks_probe_uses_the_same_address_as_the_repo_check():
    """Renamed repo: full_name is the live address, repo_key is stale."""
    from src.domains.mgmt.routes import repos as repos_mod
    from unittest.mock import patch

    new_root = "https://gitcode.com/api/v5/repos/neworg/new-slug"
    route = _Route({new_root: (200, {}), new_root + "/hooks": (200, [{"id": 7}])})
    rows = [{"repo_key": RK, "repo_name": DISPLAY_NAME, "webhook_id": 7,
             "full_name": "neworg/new-slug"}]
    with patch.object(repos_mod, "user_db") as udb, \
            patch.object(repos_mod, "_probe_repo_token", return_value="tok"), \
            patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                  return_value={"username": "t"}), \
            patch("urllib.request.urlopen", side_effect=route):
        udb.get_managed_repos.return_value = rows
        repos_mod._probe_stale_repos(1)

    assert new_root in route.urls and new_root + "/hooks" in route.urls, route.urls
    assert not any("testorg" in u for u in route.urls), route.urls
    udb.set_host_status.assert_not_called()


def test_hooks_probe_outcomes_are_visible_in_the_info_log(caplog):
    """Observability contract: an uncertain /hooks outcome stays readable at the
    default info level. The probe no longer deletes rows, so this log is the only
    trace of what the probe decided for a given repository."""
    import logging
    from unittest.mock import patch

    from src.domains.mgmt.routes import repos as repos_mod

    repo = "https://gitcode.com/api/v5/repos/testorg/path-slug"
    rows = [{"repo_key": RK, "repo_name": DISPLAY_NAME, "webhook_id": 999,
             "full_name": "testorg/path-slug"}]
    for hooks_route, expected in (((403, {}), "403"), ((200, []), "empty")):
        route = _Route({repo: (200, {}), repo + "/hooks": hooks_route})
        with caplog.at_level(logging.INFO), \
                patch.object(repos_mod, "user_db") as udb, \
                patch.object(repos_mod, "_probe_repo_token", return_value="tok"), \
                patch("src.domains.mgmt.auth.grape_account_db.get_grape_account_by_id",
                      return_value={"username": "t"}), \
                patch("urllib.request.urlopen", side_effect=route), \
                patch("src.kernel.repo_cleanup.cascade_cleanup_repo_data") as cascade:
            udb.get_managed_repos.return_value = rows
            repos_mod._probe_stale_repos(1)

        cascade.assert_not_called()
        udb.remove_managed_repo.assert_not_called()
        udb.set_host_status.assert_not_called()
        infos = [rec.getMessage() for rec in caplog.records
                 if rec.levelno == logging.INFO and "probe:" in rec.getMessage()]
        assert any(RK in msg and expected in msg for msg in infos), (expected, infos)
        caplog.clear()

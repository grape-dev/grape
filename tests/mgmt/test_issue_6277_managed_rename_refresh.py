"""Issue #6277：GitCode 仓库改名后，托管列表页进页刷新仓库名。"""
import os

SRC_DIR = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(SRC_DIR, "data", "test_sessions.db"))
os.environ.setdefault("OBS_LOG_DB", "0")
os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

from unittest.mock import patch

import pytest

from src.domains.mgmt.routes import repos as repos_mod
from src.kernel.session_manager import db, db_lock

UID = "issue-6277-user"
OLD_KEY = "gitcode:old-owner/old-name"
OLD_FULL = "old-owner/old-name"
NEW_FULL = "old-owner/new-name"


class _FakeClient:
    def __init__(self, provider, token, owner, repo):
        self.provider = provider
        self.token = token
        self.owner = owner
        self.repo = repo

    def get_repo_info(self, timeout=0):
        return {"id": 6277, "name": "new-name", "full_name": NEW_FULL}


@pytest.fixture()
def managed_old_repo():
    with db_lock:
        db.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name, webhook_id) "
            "VALUES (?,?,?,?,0)",
            (OLD_KEY, "old-owner", "old-name", OLD_FULL))
        db.execute(
            "INSERT OR REPLACE INTO user_repos "
            "(user_id, repo_key, owner, name, is_admin, is_join) "
            "VALUES (?,?,?,?,1,1)",
            (UID, OLD_KEY, "old-owner", "old-name"))
        db.commit()
    repos_mod._wait_managed_meta_refresh(5)
    repos_mod._managed_meta_refreshed_at.clear()
    try:
        yield
    finally:
        repos_mod._wait_managed_meta_refresh(5)
        with db_lock:
            db.execute("DELETE FROM managed_repos WHERE repo_key=?", (OLD_KEY,))
            db.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
            db.commit()
        repos_mod._managed_meta_refreshed_at.clear()


def _list_for_user():
    return repos_mod.list_managed_repos(
        user={"id": UID, "username": "issue6277", "org_id": ""}, q="")


def test_rename_refreshes_managed_list_and_record(managed_old_repo):
    with patch("src.domains.runtime.public.VcsApiClient", _FakeClient), \
         patch.object(repos_mod, "_probe_repo_token", return_value="TOK"):
        first = _list_for_user()
        # 请求路径只读缓存：本次响应仍为旧名，上游刷新在后台进行。
        assert next(r for r in first["repos"] if r["repo_key"] == OLD_KEY)["full_name"] == OLD_FULL
        assert repos_mod._wait_managed_meta_refresh(5), "后台刷新未在超时内结束"
        data = _list_for_user()
        assert repos_mod._wait_managed_meta_refresh(5), "后台刷新未在超时内结束"

    row = next(r for r in data["repos"] if r["repo_key"] == OLD_KEY)
    assert row["full_name"] == NEW_FULL
    assert row["name"] == "new-name"

    with db_lock:
        stored = db.execute(
            "SELECT repo_name, full_name FROM managed_repos WHERE repo_key=?",
            (OLD_KEY,)).fetchone()
    assert stored == ("new-name", NEW_FULL)


def test_refresh_failure_keeps_cached_name(managed_old_repo):
    class _ErrorClient(_FakeClient):
        def get_repo_info(self, timeout=0):
            return {"error": "HTTP 503"}

    with patch("src.domains.runtime.public.VcsApiClient", _ErrorClient), \
         patch.object(repos_mod, "_probe_repo_token", return_value="TOK"):
        _list_for_user()
        assert repos_mod._wait_managed_meta_refresh(5), "后台刷新未在超时内结束"
        data = _list_for_user()
        assert repos_mod._wait_managed_meta_refresh(5), "后台刷新未在超时内结束"

    row = next(r for r in data["repos"] if r["repo_key"] == OLD_KEY)
    assert row["full_name"] == OLD_FULL
    assert row["name"] == "old-name"
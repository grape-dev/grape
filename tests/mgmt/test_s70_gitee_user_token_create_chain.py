import asyncio
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock


REPO_KEY = "gitee:acme/web"
GC_REPO_KEY = "gitcode:acme/web"


@pytest.fixture(autouse=True)
def _init_db():
    from src.api.db_setup import init_database
    init_database()
    yield


@pytest.fixture()
def _no_preauth_user():
    return {"id": 701, "username": "s70_user", "auth_type": "", "token": ""}


def _identity_token_stub(gitee_token="tok-gitee-user", gitcode_token="tok-gitcode-user"):
    def _fake(username, provider):
        if provider == "gitee":
            return gitee_token
        if provider == "gitcode":
            return gitcode_token
        return ""
    return _fake


def _cleanup_issues():
    with db_lock:
        db.cursor().execute("DELETE FROM issue WHERE repo_key IN (?, ?)", (REPO_KEY, GC_REPO_KEY))
        db.commit()


def test_s70_gitee_user_token_derived(_no_preauth_user):
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    _cleanup_issues()
    body = TaskCreateBody(repo_key=REPO_KEY, title="S70 gitee user token",
                          description="s70", assignee="", scene_id="",
                          is_subtask_mode=0)
    seen = {}

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        seen["find_token"] = api_token
        seen["find_provider"] = provider
        return None

    def _fake_create(self, title, body="", assignee="", **kwargs):
        seen["create_token"] = self._token if hasattr(self, "_token") else None
        return {"number": 701}

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_token_stub()), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_fake_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _fake_create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=701):
        result = asyncio.run(create_task_via_issue(body, _no_preauth_user))
    assert result.get("ok") is True, f"create failed: {result}"
    assert seen.get("find_token") == "tok-gitee-user", (
        f"token should be derived from gitee identity, got {seen.get('find_token')!r}")
    assert seen.get("find_provider") == "gitee"


def test_s70_gitee_str_ident_preserved(_no_preauth_user):
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    _cleanup_issues()
    body = TaskCreateBody(repo_key=REPO_KEY, title="S70 gitee str ident",
                          description="s70", assignee="", scene_id="",
                          is_subtask_mode=0)
    captured = {}

    def _fake_create(self, title, body="", assignee="", **kwargs):
        return {"number": "IKSZ3I"}

    def _fake_ensure(repo_key, issue_num, title, description="", **kw):
        captured["ensure_issue_num"] = issue_num
        return 700

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_token_stub()), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _fake_create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", side_effect=_fake_ensure):
        result = asyncio.run(create_task_via_issue(body, _no_preauth_user))
    assert result.get("ok") is True, f"create failed: {result}"
    assert result.get("issue_number") == "IKSZ3I"
    assert captured.get("ensure_issue_num") == "IKSZ3I"


def test_s70_gitcode_parity(_no_preauth_user):
    from src.domains.runtime.issues_center import TaskCreateBody, create_task_via_issue
    _cleanup_issues()
    body = TaskCreateBody(repo_key=GC_REPO_KEY, title="S70 gitcode parity",
                          description="s70", assignee="", scene_id="",
                          is_subtask_mode=0)
    seen = {}

    def _fake_find(api_token, owner, repo, title, provider="", **kwargs):
        seen["find_token"] = api_token
        return None

    def _fake_create(self, title, body="", assignee="", **kwargs):
        return {"number": 702}

    with patch("src.api.deps._get_oauth_token_from_identity",
               side_effect=_identity_token_stub()), \
         patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_fake_find), \
         patch("src.domains.runtime.vcs.api_client.VcsApiClient.create_issue", _fake_create), \
         patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=702):
        result = asyncio.run(create_task_via_issue(body, _no_preauth_user))
    assert result.get("ok") is True, f"create failed: {result}"
    assert seen.get("find_token") == "tok-gitcode-user"

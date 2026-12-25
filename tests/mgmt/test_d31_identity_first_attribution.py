import json
from unittest.mock import patch

import pytest

from src.kernel.session_manager import db, db_lock


def _seed_account(uid: int, username: str, status: int = 1):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO grape_accounts (id, username, email, status) "
            "VALUES (?, ?, ?, ?)", (uid, username, f"{username}@t.local", status))
        db.commit()


def _seed_identity(uid: int, provider: str, ext_id: str, login: str, status: int = 1):
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO external_identities "
            "(grape_user_id, provider, external_id, external_login, external_name, status) "
            "VALUES (?, ?, ?, ?, '', ?)",
            (uid, provider, ext_id, login, status))
        db.commit()


def _seed_um(uid: int, col: str, login: str):
    with db_lock:
        db.cursor().execute(
            f"INSERT OR REPLACE INTO unified_user_mapping (user_id, {col}) VALUES (?, ?)",
            (uid, login))
        db.commit()


def _cleanup(prefix_ids=(101, 102, 103)):
    with db_lock:
        c = db.cursor()
        for uid in prefix_ids:
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (uid,))
            c.execute("DELETE FROM grape_accounts WHERE id=?", (uid,))
            c.execute("DELETE FROM unified_user_mapping WHERE user_id=?", (uid,))
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()



def test_s51_resolve_by_platform_login_hit():
    from src.domains.mgmt.auth.grape_account_db import resolve_user_id_by_platform_login
    _seed_account(101, "alice_reg")
    _seed_identity(101, "gitcode", "g-1", "alice_platform")
    assert str(resolve_user_id_by_platform_login("gitcode", "alice_platform")) == "101"
    _seed_identity(101, "gitee", "e-1", "alice_gitee")
    assert str(resolve_user_id_by_platform_login("gitee", "alice_gitee")) == "101"


def test_s51_resolve_by_platform_login_miss_shapes():
    from src.domains.mgmt.auth.grape_account_db import resolve_user_id_by_platform_login
    _seed_account(102, "bob_reg", status=0)
    _seed_identity(102, "gitcode", "g-2", "bob_platform")
    assert resolve_user_id_by_platform_login("gitcode", "bob_platform") == 0
    assert resolve_user_id_by_platform_login("gitcode", "nobody") == 0
    assert resolve_user_id_by_platform_login("", "x") == 0
    assert resolve_user_id_by_platform_login("gitcode", "") == 0


def test_s51_issues_center_identity_first_um_fallback():
    from src.domains.runtime.issues_center import _get_user_id_by_gitcode
    _seed_account(101, "alice_reg")
    _seed_identity(101, "gitcode", "g-1", "alice_platform")
    got = _get_user_id_by_gitcode("alice_platform", repo_key="gitcode:acme/web")
    assert str(got) == "101"
    _seed_account(103, "carol_reg")
    _seed_um(103, "gitcode_user", "carol_platform")
    got = _get_user_id_by_gitcode("carol_platform", repo_key="gitcode:acme/web")
    assert str(got) == "103"


def test_s51_repo_user_id_identity_first():
    from src.domains.runtime.engine.engine_select import _repo_user_id
    _seed_account(101, "alice_reg")
    _seed_identity(101, "gitcode", "g-1", "alice_platform")
    assert str(_repo_user_id("gitcode:acme/web", issue_creator="alice_platform")) == "101"
    _seed_account(103, "carol_reg")
    _seed_um(103, "gitcode_user", "carol_platform")
    assert str(_repo_user_id("gitcode:acme/web", issue_creator="carol_platform")) == "103"



def test_s51_resolve_pr_issue_id_card_driven():
    from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id

    class _C:
        def __init__(self, rk, tok):
            self.repo_key, self.token = rk, tok

        def get_pr(self, pr_number):
            assert str(pr_number) == "9"
            return {"head": {"ref": "feature/issue-282"}, "title": "misc",
                    "number": 9}

    with patch("src.domains.runtime.vcs.api_client.create_client", side_effect=_C) as cc:
        payload = {"pull_request": {"number": 9, "title": "no issue here"},
                   "repository": {"full_name": "acme/web"}}
        out = resolve_pr_issue_id(payload, api_token="tok-x", repo_key="gitee:acme/web")
    assert out == "#282"
    assert cc.call_args[0][0] == "gitee:acme/web"
    assert cc.call_args[0][1] == "tok-x"


def test_s51_resolve_pr_issue_id_error_response_short_circuits():
    from src.domains.runtime.pipeline.event_pipeline import resolve_pr_issue_id

    class _C:
        def __init__(self, rk, tok):
            pass

        def get_pr(self, pr_number):
            return {"error": "unsupported provider: gitee"}

    with patch("src.domains.runtime.vcs.api_client.create_client", side_effect=_C):
        payload = {"pull_request": {"number": 9, "title": "no issue here"},
                   "repository": {"full_name": "acme/web"}}
        out = resolve_pr_issue_id(payload, api_token="tok-x", repo_key="gitee:acme/web")
    assert out == ""

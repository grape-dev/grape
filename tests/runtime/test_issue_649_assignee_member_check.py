
import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app

from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

_uid = None

_headers = {}

OWNER = "test_649"

REPO = "hello649"

REPO_KEY = f"gitcode:{OWNER}/{REPO}"

def setup_module():
    global _uid, _headers
    _uid = grape_account_db.create_grape_account("test_649", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test_649")
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    _token = create_access_token(_uid["id"], _uid["username"], get_token_version(_uid["id"]))
    _headers = {"Authorization": f"Bearer {_token}"}
    try:
        from src.api import db_setup
        db_setup.init_database()
    except Exception:
        pass

def teardown_module():
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for t in ("events", "issue_state", "issue", "agent_tasks"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()

def _post(body):
    return RuntimeError(f"GitCode API POST issues failed (403): {body}")

def _create(title, assignee=None):
    payload = {"title": title, "description": "d", "repo_key": REPO_KEY}
    if assignee is not None:
        payload["assignee"] = assignee
    return client.post(f"/api/issues/{OWNER}/{REPO}", json=payload, headers=_headers)

class TestCreateIssueAssignee649:
    def test_no_assignee_creates_with_empty_assignee(self):
        with patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 649}) as _mock_post, \
             patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=649):
            resp = _create("t_649_no_assignee")
        assert resp.status_code == 200, resp.text
        assert resp.json()["issue_number"] == 649
        assert resp.json()["assignee"] == "", resp.text
        _mock_post.assert_called_once()
        assert _mock_post.call_args.kwargs.get("assignee", "") == "", _mock_post.call_args

    def test_no_assignee_skips_member_precheck(self):
        with patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._gitcode_assignee_member_check",
                   return_value="member") as _mock_chk, \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 649}), \
             patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=649):
            resp = _create("t_649_skip_check")
        assert resp.status_code == 200, resp.text
        _mock_chk.assert_not_called()

    def test_explicit_assignee_not_member_blocked_before_upstream(self):
        with patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._gitcode_assignee_member_check",
                   return_value="not_member"), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 1}) as _mock_post:
            resp = _create("t_649_not_member", assignee="stranger")
        assert resp.status_code == 403, resp.text
        detail = resp.json()["detail"]
        msg = detail["message"]
        assert "不是仓库" in msg, msg
        assert "stranger" in msg, msg
        assert "成员" in msg, msg
        assert "用户名" not in msg, msg
        assert detail.get("trace_id", "").startswith("tr_"), detail
        _mock_post.assert_not_called()

    def test_explicit_assignee_member_passes_precheck(self):
        with patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._gitcode_assignee_member_check",
                   return_value="member"), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 650}) as _mock_post, \
             patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=650):
            resp = _create("t_649_member", assignee="maintainer")
        assert resp.status_code == 200, resp.text
        assert resp.json()["assignee"] == "maintainer", resp.text
        assert _mock_post.call_args.kwargs.get("assignee") == "maintainer", _mock_post.call_args

    def test_precheck_unknown_upstream_403_nonmember_semantics(self):
        with patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._gitcode_assignee_member_check",
                   return_value="unknown"), \
             patch("src.domains.runtime.issues_center._create_issue_unified",
                   side_effect=_post("user stranger has no permission to assign")):
            resp = _create("t_649_up_403", assignee="stranger")
        assert resp.status_code == 403, resp.text
        detail = resp.json()["detail"]
        msg = detail["message"]
        assert "无权指派" in msg, msg
        assert "成员" in msg, msg
        assert "用户名" not in msg, msg
        assert detail.get("trace_id", "").startswith("tr_"), detail
        assert "user stranger has no permission" in detail.get("upstream_detail", ""), detail

from src.domains.mgmt.auth import grape_account_db

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db")

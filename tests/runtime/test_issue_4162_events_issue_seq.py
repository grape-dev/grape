import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.kernel.session_manager import db, db_lock
from src.domains.mgmt.auth.grape_account_db import create_grape_account

OWNER, REPO = "issue4162", "filtertest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue4162_t"

client = TestClient(app)

_uid = None
_headers = {}


def _jwt_access_token(user_id, username):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    with db_lock:
        c = db.cursor()
        c.execute("SELECT token_version FROM grape_accounts WHERE id=?", (user_id,))
        row = c.fetchone()
    ver = row[0] if row else 0
    return create_access_token(user_id, username, ver)


def setup_module():
    global _uid, _headers
    with db_lock:
        c = db.cursor()
        c.execute("SELECT id, username FROM grape_accounts WHERE username=?", (USERNAME,))
        row = c.fetchone()
        if row:
            _uid = {"id": row[0], "username": row[1]}
        else:
            acct = create_grape_account(USERNAME, email="", password="pw123",
                                        nickname=USERNAME, email_verified=True)
            assert acct, f"create test user {USERNAME} failed"
            _uid = {"id": acct["id"], "username": acct["username"]}
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers["Authorization"] = f"Bearer {_token}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos (repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) VALUES (?,?,1,1)",
            (_uid["id"], REPO_KEY))
        db.commit()


def teardown_module():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
        try:
            c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        except Exception:
            pass
        try:
            c.execute("DELETE FROM issue_state WHERE repo_key=?", (REPO_KEY,))
        except Exception:
            pass
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _insert_event(issue_id, status="completed", entity_type="", agent_type="issue"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, entity_type, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, "issue_opened", agent_type,
             f"evt-{issue_id or 'none'}", "s", status, entity_type, "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


@pytest.fixture(autouse=True)
def _seed_events():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    seqs = {
        "i101_done": _insert_event("#101", "completed"),
        "i101_running": _insert_event("#101", "running"),
        "i7": _insert_event("#7", "completed"),
        "pr7": _insert_event("#pr_7", "completed", entity_type="pull_request"),
        "bare123": _insert_event("123", "completed"),
        "noissue": _insert_event("", "completed"),
    }
    yield seqs
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


LIST_URL = f"/api/events/{OWNER}/{REPO}"


class TestEventsListIssueFilter:

    def test_issue_hash_form(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "#101"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 2
        assert all(e["issue_id"] == "#101" for e in d["events"])

    def test_issue_bare_form_normalized(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "101"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 2

    def test_issue_extra_hash_normalized(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "##101"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 2

    def test_issue_bare_storage_form_matched(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "123"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["issue_id"] == "123"

    def test_issue_pr_passthrough(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "#pr_7"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["issue_id"] == "#pr_7"

    def test_issue_pr_bare_form_passthrough(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "pr_7"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["issue_id"] == "#pr_7"

    def test_issue_empty_returns_empty(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": ""}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 0
        assert d["events"] == []
        assert d["seq_scope"] == "live"

    def test_issue_hash_zero_returns_empty(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "#0"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 0
        assert d["events"] == []

    def test_issue_combined_with_status(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "#101", "status": "running"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["status"] == "running"

    def test_issue_miss_returns_empty(self, _seed_events):
        r = client.get(LIST_URL, params={"issue": "#999"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 0

    def test_no_issue_param_returns_all(self, _seed_events):
        r = client.get(LIST_URL, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 6


class TestEventsListSeqFilter:

    def test_seq_exact_hit(self, _seed_events):
        target = _seed_events["i101_done"]
        r = client.get(LIST_URL, params={"seq": target}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["seq"] == target

    def test_seq_miss_returns_empty(self, _seed_events):
        r = client.get(LIST_URL, params={"seq": 99999999}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 0
        assert d["events"] == []

    def test_seq_with_issue_consistent(self, _seed_events):
        target = _seed_events["i101_done"]
        r = client.get(LIST_URL, params={"seq": target, "issue": "#101"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["seq"] == target

    def test_seq_with_issue_inconsistent_returns_empty(self, _seed_events):
        target = _seed_events["i101_done"]
        r = client.get(LIST_URL, params={"seq": target, "issue": "#7"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 0
        assert d["events"] == []

    def test_seq_ignores_page_offset(self, _seed_events):
        target = _seed_events["i7"]
        r = client.get(LIST_URL, params={"seq": target, "page": 2}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["seq"] == target

    def test_seq_scope_live_in_response(self, _seed_events):
        r = client.get(LIST_URL, headers=_headers)
        assert r.status_code == 200
        assert r.json()["seq_scope"] == "live"

    def test_seq_scope_live_with_seq_filter(self, _seed_events):
        target = _seed_events["i7"]
        r = client.get(LIST_URL, params={"seq": target}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["seq_scope"] == "live"

    def test_seq_combined_with_status(self, _seed_events):
        target = _seed_events["i101_done"]
        r = client.get(LIST_URL, params={"seq": target, "status": "completed"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 1


class TestIssueFilterAlignsWithIssuesView:

    def _issues_events_total(self, num):
        r = client.get(f"/api/issues/{OWNER}/{REPO}/{num}/events", headers=_headers)
        assert r.status_code == 200, r.text
        return r.json()["total"]

    def test_pr_typed_event_excluded_from_issue_filter(self, _seed_events):
        _insert_event("#101", "completed", entity_type="pull_request")
        r = client.get(LIST_URL, params={"issue": "#101"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 2
        assert all(e.get("entity_type") != "pull_request" for e in d["events"])

    def test_total_matches_issues_events_view(self, _seed_events):
        _insert_event("#101", "completed", entity_type="pull_request")
        r = client.get(LIST_URL, params={"issue": "101"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == self._issues_events_total("101")

    def test_pr_typed_row_of_other_number_excluded(self, _seed_events):
        _insert_event("#7", "completed", entity_type="pull_request")
        r = client.get(LIST_URL, params={"issue": "#7"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 1

    def test_pr_subscription_ref_passthrough_unaffected(self, _seed_events):
        _insert_event("#7", "completed", entity_type="pull_request")
        r = client.get(LIST_URL, params={"issue": "#pr_7"}, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 1
        assert d["events"][0]["issue_id"] == "#pr_7"

    def test_legacy_rows_without_entity_type_kept(self, _seed_events):
        _insert_event("#101", "completed", entity_type="")
        r = client.get(LIST_URL, params={"issue": "#101"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 3

    def test_unfiltered_list_still_returns_pr_typed_events(self, _seed_events):
        _insert_event("#101", "completed", entity_type="pull_request")
        r = client.get(LIST_URL, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 7

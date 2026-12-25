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

OWNER, REPO = "issue4162", "counttest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue4162_cnt_t"
NUM = "77"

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
    global _uid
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


def _insert_event(issue_id, status="completed", entity_type=""):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, entity_type, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, "issue_opened", "issue", f"evt-{issue_id}", "s", status, entity_type, "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


def _insert_issue_card(number):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) VALUES (?,?,?,?,?,?)",
            (_uid["id"], "", REPO_KEY, number, f"card-{number}", "active"))
        rowid = c.lastrowid
        db.commit()
    return rowid


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    seqs = {
        "first": _insert_event(f"#{NUM}", "completed"),
        "second": _insert_event(f"#{NUM}", "completed"),
    }
    yield seqs
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        db.commit()


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
EVENTS_URL = f"{DETAIL_URL}/events"

def _read_failed_groups():
    import src.domains.runtime.routes.issues as _issues_mod
    return _issues_mod.IssueEventGroups({}, read_failed=True)


class TestNormalConsistency:
    def test_detail_events_count_equals_events_view_total(self, _seed):
        det = client.get(DETAIL_URL, headers=_headers)
        assert det.status_code == 200
        d = det.json()
        evs = client.get(EVENTS_URL, headers=_headers)
        assert evs.status_code == 200
        e = evs.json()
        assert d["events_count"] == len(d["events"]) == e["total"] == 2


class TestGroupReadErrorSentinel:
    def test_read_failed_returns_distinguishable_sentinel(self, _seed, monkeypatch):
        import types
        import src.domains.runtime.routes.issues as issues_mod

        class _BoomCursor:
            def execute(self, *a, **k):
                raise RuntimeError("simulated db read failure")

            def fetchall(self):
                return []

        fake_db = types.SimpleNamespace(cursor=lambda: _BoomCursor())
        monkeypatch.setattr(issues_mod, "_rt_db", fake_db)
        g = issues_mod._group_events_by_issue([REPO_KEY])
        assert issues_mod._group_read_failed(g) is True


class TestIssuesEventsViewReadError:
    def test_read_error_retry_recovers_real_events(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        real = issues_mod._group_events_by_issue
        calls = {"n": 0}

        def flaky(repo_keys, numbers=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return _read_failed_groups()
            return real(repo_keys, numbers=numbers)

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", flaky)
        r = client.get(EVENTS_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 2
        assert d["events"][0]["seq"] in (_seed["first"], _seed["second"])

    def test_read_error_persistent_is_distinguishable(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod

        def always_fail(repo_keys, numbers=None):
            return _read_failed_groups()

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", always_fail)
        _insert_issue_card(NUM)
        r = client.get(EVENTS_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 0
        assert d["read_error"] is True


class TestIssueDetailVcsFallback:
    def test_vcs_fallback_backfills_local_events(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        real = issues_mod._group_events_by_issue
        calls = {"n": 0}

        def flaky(repo_keys, numbers=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                return _read_failed_groups()
            return real(repo_keys, numbers=numbers)

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", flaky)
        monkeypatch.setattr(
            issues_mod, "_vcs_issue_lookup",
            lambda owner, repo, number, user: {
                "provider": "gitcode",
                "issue": {"id": 777001, "number": int(NUM), "title": f"vcs issue {NUM}",
                          "state": "open", "assignee": "", "user": {"login": "someone"}},
            })
        r = client.get(DETAIL_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["source"] == "vcs"
        assert d["events_count"] == 2
        assert len(d["events"]) == 2
        assert sorted(e["seq"] for e in d["events"]) == sorted(_seed.values())

    def test_vcs_fallback_without_local_events_stays_zero(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(
            issues_mod, "_vcs_issue_lookup",
            lambda owner, repo, number, user: {
                "provider": "gitcode",
                "issue": {"id": 777002, "number": int(NUM), "title": f"vcs issue {NUM}",
                          "state": "open", "assignee": "", "user": {"login": "someone"}},
            })
        url = f"/api/issues/{OWNER}/{REPO}/88"
        r = client.get(url, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["source"] == "vcs"
        assert d["events_count"] == 0
        assert d["events"] == []

    def test_detail_read_error_persistent_is_distinguishable(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod

        def always_fail(repo_keys, numbers=None):
            return _read_failed_groups()

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", always_fail)
        _insert_issue_card(NUM)
        r = client.get(DETAIL_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["events_count"] == 0
        assert d["events"] == []
        assert d["events_read_error"] is True

    def test_vcs_fallback_pipeline_matches_backfilled_events(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        real = issues_mod._group_events_by_issue
        calls = {"n": 0}

        def flaky(repo_keys, numbers=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                return _read_failed_groups()
            return real(repo_keys, numbers=numbers)

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", flaky)
        monkeypatch.setattr(
            issues_mod, "_vcs_issue_lookup",
            lambda owner, repo, number, user: {
                "provider": "gitcode",
                "issue": {"id": 777010, "number": int(NUM), "title": f"vcs issue {NUM}",
                          "state": "open", "assignee": "", "user": {"login": "someone"}},
            })
        r = client.get(DETAIL_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["source"] == "vcs"
        assert d["events_count"] == 2
        assert len(d["pipeline"]["segments"]) == 2
        assert d["pipeline"]["status"] != "unknown"
        assert all(seg.get("seq_source") == "live" for seg in d["pipeline"]["segments"])
        assert [seg["seq"] for seg in d["pipeline"]["segments"]] == [e["seq"] for e in d["events"]]

    def test_vcs_fallback_read_error_recovers_without_flag(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        real = issues_mod._group_events_by_issue
        calls = {"n": 0}

        def flaky(repo_keys, numbers=None):
            calls["n"] += 1
            if calls["n"] <= 2:
                return _read_failed_groups()
            return real(repo_keys, numbers=numbers)

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", flaky)
        monkeypatch.setattr(
            issues_mod, "_vcs_issue_lookup",
            lambda owner, repo, number, user: {
                "provider": "gitcode",
                "issue": {"id": 777003, "number": int(NUM), "title": f"vcs issue {NUM}",
                          "state": "open", "assignee": "", "user": {"login": "someone"}},
            })
        r = client.get(DETAIL_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["source"] == "vcs"
        assert d["events_count"] == 2
        assert "events_read_error" not in d


class TestGroupNarrowedNumbersBareForm:
    def test_narrowed_numbers_matches_bare_storage_form(self, _seed, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        _insert_event("66", "completed")
        g = issues_mod._group_events_by_issue([REPO_KEY], numbers=["66"])
        evs = issues_mod._issue_group_events(g, [REPO_KEY], "66") or []
        assert len(evs) == 1

    def test_narrowed_numbers_keeps_hash_form(self, _seed):
        import src.domains.runtime.routes.issues as issues_mod
        g = issues_mod._group_events_by_issue([REPO_KEY], numbers=[NUM])
        assert len(issues_mod._issue_group_events(g, [REPO_KEY], NUM) or []) == 2

    def test_narrowed_numbers_excludes_pr_events(self, _seed):
        import src.domains.runtime.routes.issues as issues_mod
        _insert_event("#pr_66", "completed", entity_type="pull_request")
        g = issues_mod._group_events_by_issue([REPO_KEY], numbers=["66"])
        assert (g.get("66") or []) == []

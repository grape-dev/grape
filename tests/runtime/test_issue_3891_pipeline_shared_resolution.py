import os
import sys
import uuid
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.runtime.routes import issues as issues_mod
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

OWNER = "org"

REPO = "hosted"

REPO_KEY = f"gitcode:{OWNER}/{REPO}"

ISSUE_NUMBERS = (42, 119, 120, 121, 122, 123, 124, 125)

_uid = None


def _session_headers(repo_key=REPO_KEY, agent_type="coding"):
    from src.kernel.auth_sdk import auth_token
    tok = auth_token.issue_session_token(
        session_key=f"i3891-{uuid.uuid4().hex}", repo_key=repo_key, agent_type=agent_type,
        user_id=(_uid["id"] if _uid else 0))
    return {"Authorization": f"Bearer {tok}"}


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='i3891_user'")
        db.commit()
    from src.domains.mgmt.auth import grape_account_db
    _uid = grape_account_db.create_grape_account(
        "i3891_user", email=None, password=uuid.uuid4().hex)
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("i3891_user")
    _cleanup()
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()


def teardown_module():
    _cleanup()
    if _uid:
        from src.domains.mgmt.auth import grape_account_db
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_accounts WHERE username='i3891_user'")
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _cleanup():
    with db_lock:
        c = db.cursor()
        for table in ("events", "issue", "issue_state", "agent_tasks"):
            try:
                c.execute(f"DELETE FROM {table} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _mk_registered(number, stage="qa", with_event=True):
    from src.api.session_store import set_issue_stage
    set_issue_stage(REPO_KEY, f"#{number}", stage, stage, assignee="grape_bot")
    if with_event:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (REPO_KEY, f"#{number}", "issue_opened", "vod", f"Title #{number}", "s", "completed"))
            db.commit()


def _hosted_issue(number):
    return {"provider": "gitcode",
            "issue": {"id": 4491800 + int(number), "number": int(number),
                      "title": f"外部托管仓既有需求 #{number}", "state": "open"}}


def _vcs_lookup_by_number(owner, repo, number, user):
    return _hosted_issue(number)


def _internal_row_count(number):
    with db_lock:
        row = db.cursor().execute(
            "SELECT COUNT(*) FROM issue WHERE repo_key=? AND issue_number=?",
            (REPO_KEY, int(number))).fetchone()
    return int(row[0] or 0)


class TestPipelineVcsFallback:
    def test_pipeline_vcs_fallback_returns_empty_pipeline(self):
        _cleanup()
        with patch.object(issues_mod, "_vcs_issue_lookup", side_effect=_vcs_lookup_by_number):
            r = client.get(f"/api/issues/{OWNER}/{REPO}/124/pipeline", headers=_session_headers())
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["status"] == "unknown"
        assert p["segments"] == []
        assert p["issue"]["number"] == 124
        assert p["diagnostics"] == {
            "exists": True,
            "has_pipeline_data": False,
            "reason": "issue_unregistered",
            "source": "vcs",
        }

    def test_eight_numbers_two_endpoints_agree(self):
        _cleanup()
        with patch.object(issues_mod, "_vcs_issue_lookup", side_effect=_vcs_lookup_by_number):
            for n in ISSUE_NUMBERS:
                d = client.get(f"/api/issues/{OWNER}/{REPO}/{n}", headers=_session_headers())
                p = client.get(f"/api/issues/{OWNER}/{REPO}/{n}/pipeline", headers=_session_headers())
                assert d.status_code == 200, (n, d.text)
                assert p.status_code == 200, (n, p.text)
                _d, _p = d.json(), p.json()
                assert _d["source"] == "vcs" and _d["issue_id"] is None
                assert _d["pipeline"]["status"] == _p["status"] == "unknown"
                assert _d["pipeline"]["segments"] == _p["segments"] == []
                assert _p["diagnostics"]["exists"] is True
                assert _p["diagnostics"]["has_pipeline_data"] is False
                assert _p["issue"]["number"] == _d["number"] == n


class TestMissingSemantics:
    def test_truly_missing_404_is_discriminable(self):
        _cleanup()
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   return_value=("missing", {})):
            d = client.get(f"/api/issues/{OWNER}/{REPO}/124", headers=_session_headers())
            p = client.get(f"/api/issues/{OWNER}/{REPO}/124/pipeline", headers=_session_headers())
        assert d.status_code == 404 and p.status_code == 404
        _dd, _pd = d.json()["detail"], p.json()["detail"]
        assert _dd["code"] == 404 and _pd["code"] == 404
        assert _dd["reason"] == "issue_not_found"
        assert _pd["reason"] == "issue_not_found"
        assert _dd["error_code"] == "issue_not_found"
        assert _pd["error_code"] == "issue_not_found"

    def test_unverifiable_vcs_404_internal_sync_missing(self):
        _cleanup()
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   return_value=("unknown", {})):
            d = client.get(f"/api/issues/{OWNER}/{REPO}/124", headers=_session_headers())
            p = client.get(f"/api/issues/{OWNER}/{REPO}/124/pipeline", headers=_session_headers())
        assert d.status_code == 404 and p.status_code == 404
        assert d.json()["detail"]["reason"] == "internal_sync_missing"
        assert p.json()["detail"]["reason"] == "internal_sync_missing"


class TestRegisteredIssueUnchanged:
    def test_registered_issue_pipeline_shape_unchanged(self):
        _cleanup()
        _mk_registered(42, stage="qa", with_event=True)
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None) as _lookup:
            r = client.get(f"/api/issues/{OWNER}/{REPO}/42/pipeline", headers=_session_headers())
        assert r.status_code == 200, r.text
        p = r.json()
        assert len(p["segments"]) >= 1
        assert "diagnostics" not in p
        assert "source" not in p
        _lookup.assert_not_called()

    def test_registered_issue_without_events_unchanged(self):
        _cleanup()
        _mk_registered(119, stage="vod", with_event=False)
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None):
            r = client.get(f"/api/issues/{OWNER}/{REPO}/119/pipeline", headers=_session_headers())
        assert r.status_code == 200, r.text
        p = r.json()
        assert p["segments"] == [] and p["status"] == "unknown"
        assert "diagnostics" not in p


class TestPipelineReadOnly:
    def test_pipeline_does_not_backfill_internal_row(self):
        _cleanup()
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   return_value=("exists", {"title": "外部托管仓既有需求"})), \
             patch("src.domains.runtime.issues_center.ensure_issue_task",
                   side_effect=AssertionError("pipeline 不得补建内部行")):
            r = client.get(f"/api/issues/{OWNER}/{REPO}/125/pipeline", headers=_session_headers())
        assert r.status_code == 200, r.text
        assert r.json()["diagnostics"]["exists"] is True
        assert _internal_row_count(125) == 0

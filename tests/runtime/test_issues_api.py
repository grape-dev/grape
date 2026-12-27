
import os, json, io, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")

from fastapi.testclient import TestClient

from src.api.main import app

from src.domains.mgmt.user import db as user_db

from src.domains.mgmt.auth import grape_account_db

from src.kernel.session_manager import db, db_lock

def _jwt_access_token(user_id, username="test"):
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    return create_access_token(user_id, username, get_token_version(user_id))

client = TestClient(app)

_uid = None

_headers = {}

OWNER = "test_issues"

REPO = "hello"

REPO_KEY = f"gitcode:{OWNER}/{REPO}"

def setup_module():
    global _uid, _headers
    _uid = grape_account_db.create_grape_account("test_issues", email=None, password="test123")
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username("test_issues")
    _token = _jwt_access_token(_uid["id"], _uid["username"])
    _headers = {"Authorization": f"Bearer {_token}"}
    try:
        from src.api import db_setup
        db_setup.init_database()
    except Exception:
        pass
    with db_lock:
        db.cursor().execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()

def teardown_module():
    with db_lock:
        c = db.cursor()
        for t in ("events", "issue_state", "issue", "agent_tasks", "managed_repos"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()

def _mk_issue_state(number, stage="qa", owner="qa", scene="default", assignee="grape_bot"):
    from src.api.session_store import set_issue_stage, set_issue_scene
    iid = f"#{number}"
    set_issue_stage(REPO_KEY, iid, stage, owner, assignee=assignee)
    if scene:
        set_issue_scene(REPO_KEY, iid, scene, 0)

def _mk_event(number, ev_type="issue_opened", agent="vod", status="completed"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (REPO_KEY, f"#{number}", ev_type, agent, f"Title #{number}", f"Summary #{number}", status))
        seq = c.lastrowid
        db.commit()
        return seq

def _mk_task(number, status="processing"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "SELECT ?, ?, ?, ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM issue WHERE repo_key=? AND issue_number=?)",
            (_uid["id"], "grape_bot", REPO_KEY, number, f"Task #{number}", status,
             REPO_KEY, number))
        c.execute(
            "UPDATE issue SET status=? WHERE repo_key=? AND issue_number=?",
            (status, REPO_KEY, number))
        db.commit()

class TestListIssues:
    def test_empty_repo(self):
        resp = client.get(f"/api/issues/{OWNER}/{REPO}", headers=_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["issues"] == [] and data["total"] == 0

    def test_aggregates_stage_and_status(self):
        _mk_issue_state(5, stage="qa", owner="qa", scene="default")
        _mk_event(5, "issue_opened", "vod")
        _mk_event(5, "pull_request_updated", "qa")
        _mk_task(5, status="processing")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}", headers=_headers)
        assert resp.status_code == 200
        issues = resp.json()["issues"]
        assert len(issues) >= 1
        it = next(i for i in issues if i["number"] == 5)
        assert it["stage"] == "qa"
        assert it["task_status"] == "processing"
        assert it["owner_agent"] == "qa"
        assert it["scene_id"] == "default"
        assert it["events_count"] == 2
        assert it["latest_event"]["event_type"] == "pull_request_updated"

    def test_events_only_scoped_by_issue(self):
        _mk_issue_state(6, stage="sre")
        _mk_event(6, "issue_opened", "vod")
        _mk_event(6, "pull_request_merged", "sre")
        _mk_issue_state(7, stage="vod")
        _mk_event(7, "issue_opened", "vod")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}", headers=_headers)
        it6 = next(i for i in resp.json()["issues"] if i["number"] == 6)
        it7 = next(i for i in resp.json()["issues"] if i["number"] == 7)
        assert it6["events_count"] == 2
        assert it7["events_count"] == 1

    def test_requires_auth(self):
        resp = client.get(f"/api/issues/{OWNER}/{REPO}")
        assert resp.status_code == 401

class TestIssueDetail:
    def test_detail_not_found(self):
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/99999", headers=_headers)
        assert resp.status_code == 404

    def test_detail_aggregate(self):
        _mk_issue_state(8, stage="coding", owner="coding", scene="iac")
        _mk_event(8, "issue_opened", "vod")
        _mk_event(8, "pull_request_opened", "coding")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/8", headers=_headers)
        assert resp.status_code == 200
        d = resp.json()
        assert d["stage"] == "coding" and d["owner_agent"] == "coding"
        assert d["scene_id"] == "iac"
        assert len(d["events"]) == 2
        assert "pipeline" in d

    def test_detail_issue_id_is_internal_card_id(self):
        _mk_issue_state(12, stage="vod", owner="vod", scene="default")
        with db_lock:
            c = db.cursor()
            row = c.execute(
                "SELECT id FROM issue WHERE repo_key=? AND issue_number=?",
                (REPO_KEY, 12)).fetchone()
        assert row, "issue card row missing"
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/12", headers=_headers)
        assert resp.status_code == 200
        d = resp.json()
        assert d["number"] == 12
        assert d["issue_id"] == row[0]
        assert isinstance(d["issue_id"], int)
        assert d["issue_id"] != d["number"] or d["issue_id"] >= 1

    def test_detail_no_issue_state_fallback(self):
        _mk_event(9, "issue_opened", "vod")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/9", headers=_headers)
        assert resp.status_code == 200
        d = resp.json()
        assert d["stage"] == "vod"
        assert len(d["events"]) == 1

class TestIssueEvents:
    def test_events_scope(self):
        _mk_issue_state(10, stage="qa")
        _mk_event(10, "issue_opened", "vod")
        _mk_event(10, "pull_request_updated", "qa")
        _mk_issue_state(11, stage="vod")
        _mk_event(11, "issue_opened", "vod")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/10/events", headers=_headers)
        assert resp.status_code == 200
        evs = resp.json()["events"]
        assert len(evs) == 2
        assert all(e["event_type"] in ("issue_opened", "pull_request_updated") for e in evs)

    def test_events_empty(self):
        _mk_issue_state(12, stage="done")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/12/events", headers=_headers)
        assert resp.status_code == 200
        d = resp.json()
        assert d["events"] == [] and d["segments"] == []
        assert d["total"] == 0
        assert d["events_count"] == 0
        assert d["source"] == "ledger"
        assert "code" not in d

    def test_events_not_found(self):
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/99998/events", headers=_headers)
        assert resp.status_code == 404

class TestIssuePipeline:
    def test_pipeline_without_archive(self):
        _mk_issue_state(13, stage="sre")
        _mk_event(13, "issue_opened", "vod")
        _mk_event(13, "pull_request_merged", "sre")
        resp = client.get(f"/api/issues/{OWNER}/{REPO}/13/pipeline", headers=_headers)
        assert resp.status_code == 200
        p = resp.json()
        assert "segments" in p
        assert len(p["segments"]) >= 1
        assert p["segments"][0]["seq"] >= 1

    def test_pipeline_not_found(self):
        from unittest.mock import patch
        from src.domains.runtime.routes import issues as issues_mod
        with patch.object(issues_mod, "_vcs_issue_lookup", return_value=None), \
             patch("src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
                   return_value=("missing", {})):
            resp = client.get(f"/api/issues/{OWNER}/{REPO}/99997/pipeline", headers=_headers)
        assert resp.status_code == 404
        detail = resp.json()["detail"]
        assert detail["reason"] == "issue_not_found"
        assert detail["error_code"] == "issue_not_found"

class TestCreateIssue:
    def test_create_missing_fields(self):
        resp = client.post(f"/api/issues/{OWNER}/{REPO}", json={"title": ""}, headers=_headers)
        assert resp.status_code == 400

    def test_create_ok(self):
        from unittest.mock import patch
        _mk_issue_state(20, stage="vod")
        with patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None),              patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"),              patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 20}),              patch("src.domains.runtime.issues_center.ensure_issue_task") as _mock_ensure:
            _mock_ensure.return_value = 20
            resp = client.post(
                f"/api/issues/{OWNER}/{REPO}",
                json={"title": "新需求", "description": "描述", "repo_key": REPO_KEY},
                headers=_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("issue_number") == 20
        assert data.get("created") is True

    def test_create_duplicate_title_not_blocked(self):
        from unittest.mock import patch
        with patch("src.api.deps.get_user_token_for_repo", return_value="test_tok"),              patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None),              patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 21}),              patch("src.domains.runtime.issues_center.ensure_issue_task") as _mock_ensure:
            _mock_ensure.return_value = 21
            resp = client.post(
                f"/api/issues/{OWNER}/{REPO}",
                json={"title": "重复标题", "description": "描述", "repo_key": REPO_KEY},
                headers=_headers)
        assert resp.status_code == 200, f"expected 200, got {resp.status_code}: {resp.text[:300]}"
        data = resp.json()
        assert data.get("issue_number") == 21
        assert data.get("created") is True


    def test_create_dedup_401_user_token_refresh_fail_reauth(self):
        from unittest.mock import patch
        def _raise_401(*a, **k):
            raise RuntimeError("GitCode API GET https://gitcode.com/api/v5/repos/o/r/issues?state=open failed (401): UNAUTHORIZED")
        with patch("src.api.deps.get_user_token_for_repo", return_value="dead_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_raise_401), \
             patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value=""):
            resp = client.post(f"/api/issues/{OWNER}/{REPO}",
                               json={"title": "t_401", "description": "d", "repo_key": REPO_KEY},
                               headers=_headers)
        assert resp.status_code == 401, resp.text
        detail = resp.json()["detail"]
        assert detail.get("action") == "reauth_required", detail
        assert "登录已失效" in detail["message"], detail
        assert "重新授权" in detail["message"] or "重新绑定" in detail["message"], detail
        assert "Bot Token" not in detail["message"], detail

    def test_create_dedup_401_user_token_refresh_ok_proceeds(self):
        from unittest.mock import patch
        calls = {"n": 0}
        def _dedup(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("GitCode API GET ... failed (401): UNAUTHORIZED")
            return None
        with patch("src.api.deps.get_user_token_for_repo", return_value="dead_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_dedup), \
             patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value="new_tok"), \
             patch("src.domains.runtime.issues_center._create_issue_unified", return_value={"number": 23}), \
             patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=23):
            resp = client.post(f"/api/issues/{OWNER}/{REPO}",
                               json={"title": "t_401b", "description": "d", "repo_key": REPO_KEY},
                               headers=_headers)
        assert resp.status_code == 200, resp.text
        assert calls["n"] == 2
        assert resp.json()["issue_number"] == 23

    def test_create_dedup_401_user_token_retry_still_fails_reauth(self):
        from unittest.mock import patch
        def _raise_401(*a, **k):
            raise RuntimeError("GitCode API GET ... failed (401): UNAUTHORIZED")
        with patch("src.api.deps.get_user_token_for_repo", return_value="dead_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_raise_401), \
             patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value="new_tok"):
            resp = client.post(f"/api/issues/{OWNER}/{REPO}",
                               json={"title": "t_401c", "description": "d", "repo_key": REPO_KEY},
                               headers=_headers)
        assert resp.status_code == 401, resp.text
        detail = resp.json()["detail"]
        assert detail.get("action") == "reauth_required", detail
        assert "登录已失效" in detail["message"], detail

    def test_create_post_401_user_token_reauth(self):
        from unittest.mock import patch
        def _raise_401(*a, **k):
            raise RuntimeError("GitCode API POST issues failed (401): UNAUTHORIZED")
        with patch("src.api.deps.get_user_token_for_repo", return_value="dead_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._create_issue_unified", side_effect=_raise_401), \
             patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value=""):
            resp = client.post(f"/api/issues/{OWNER}/{REPO}",
                               json={"title": "t_post401", "description": "d", "repo_key": REPO_KEY},
                               headers=_headers)
        assert resp.status_code == 401, resp.text
        detail = resp.json()["detail"]
        assert detail.get("action") == "reauth_required", detail
        assert "登录已失效" in detail["message"], detail
        assert "Bot Token" not in detail["message"], detail

    def test_create_post_401_user_token_refresh_ok_proceeds(self):
        from unittest.mock import patch
        calls = {"post": 0}
        def _post(*a, **k):
            calls["post"] += 1
            if calls["post"] == 1:
                raise RuntimeError("GitCode API POST issues failed (401): UNAUTHORIZED")
            return {"number": 24}
        with patch("src.api.deps.get_user_token_for_repo", return_value="dead_tok"), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", return_value=None), \
             patch("src.domains.runtime.issues_center._create_issue_unified", side_effect=_post), \
             patch("src.domains.runtime.vcs.human_token.refresh_user_token", return_value="new_tok"), \
             patch("src.domains.runtime.issues_center.ensure_issue_task", return_value=24):
            resp = client.post(f"/api/issues/{OWNER}/{REPO}",
                               json={"title": "t_post401b", "description": "d", "repo_key": REPO_KEY},
                               headers=_headers)
        assert resp.status_code == 200, resp.text
        assert calls["post"] == 2
        assert resp.json()["issue_number"] == 24

    def test_create_dedup_401_github_bot_token_message(self):
        from unittest.mock import patch
        def _raise_401(*a, **k):
            raise RuntimeError("GitHub API GET ... failed (401): unauthorized")
        from src.domains.mgmt.auth.credential_resolver import CredentialResolution
        with patch("src.domains.mgmt.auth.credential_resolver.resolve_credential_detailed",
                   return_value=CredentialResolution(ok=True, token="gh_bot_tok",
                                                     source="rc", level="repo_bot")), \
             patch("src.domains.runtime.issues_center._find_open_issue_by_title", side_effect=_raise_401):
            resp = client.post("/api/issues/gh_owner/gh_repo",
                               json={"title": "t_gh", "description": "d",
                                     "repo_key": "github:gh_owner/gh_repo"},
                               headers=_headers)
        assert resp.status_code == 401, resp.text
        detail = resp.json()["detail"]
        assert detail.get("error_code") == "TOKEN_REJECTED_UPSTREAM", detail
        assert "Bot Token" in detail["message"], detail
        assert "action" not in detail, detail
        assert "unauthorized" not in detail["message"].lower(), detail
        assert detail.get("trace_id", "").startswith("tr_"), detail

class TestListIssuesPaging:

    P_OWNER = "test542i"
    P_REPO = "paging"
    P_REPO_KEY = f"gitcode:{P_OWNER}/{P_REPO}"

    def _mk_many(self, start, count, status):
        from datetime import datetime, timedelta
        _base = datetime(2026, 10, 1)
        with db_lock:
            c = db.cursor()
            for i in range(start, start + count):
                c.execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, created_at) "
                    "SELECT ?, ?, ?, ?, ?, ?, ? WHERE NOT EXISTS "
                    "(SELECT 1 FROM issue WHERE repo_key=? AND issue_number=?)",
                    (_uid["id"], "grape_bot", self.P_REPO_KEY, i, f"Task #{i}", status,
                     (_base + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M:%S"),
                     self.P_REPO_KEY, i))
            db.commit()

    def _get(self, qs=""):
        return client.get(f"/api/issues/{self.P_OWNER}/{self.P_REPO}{qs}", headers=_headers)

    def _clean(self):
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM issue WHERE repo_key=?", (self.P_REPO_KEY,))
            c.execute("DELETE FROM events WHERE repo_key=?", (self.P_REPO_KEY,))
            db.commit()

    def setup_method(self):
        self._clean()

    def teardown_method(self):
        self._clean()

    def test_default_truncates_terminal_to_recent_30(self):
        self._mk_many(5000, 2, "processing")
        self._mk_many(5100, 35, "completed")
        resp = self._get("?mode=time")
        assert resp.status_code == 200
        data = resp.json()
        issues = data["issues"]
        assert len(issues) == 32, f"expected 32 (2 non-terminal + 30 recent terminal), got {len(issues)}"
        nums = {i["issue_number"] for i in issues}
        assert 5000 in nums and 5001 in nums
        terminal = [n for n in nums if n >= 5100]
        assert len(terminal) == 30
        assert 5100 not in terminal and 5101 not in terminal
        assert 5134 in terminal

    def test_default_mode_ordering_with_truncation(self):
        self._mk_many(5700, 2, "processing")
        self._mk_many(5710, 3, "active")
        self._mk_many(5720, 35, "completed")
        resp = self._get("")
        assert resp.status_code == 200
        issues = resp.json()["issues"]
        assert len(issues) == 35, f"expected 35, got {len(issues)}"
        statuses = [i["status"] for i in issues]
        assert set(statuses[:5]) == {"active", "processing"}
        assert all(s == "completed" for s in statuses[5:])
        actives = [i["issue_number"] for i in issues if i["status"] == "active"]
        assert actives == sorted(actives, reverse=True)

    def test_recent_terminal_zero_returns_all(self):
        self._mk_many(5200, 35, "completed")
        resp = self._get("?mode=time&recent_terminal=0")
        assert resp.status_code == 200
        assert len(resp.json()["issues"]) == 35

    def test_explicit_terminal_status_bypasses_truncation(self):
        self._mk_many(5300, 35, "completed")
        resp = self._get("?status=completed")
        assert resp.status_code == 200
        assert len(resp.json()["issues"]) == 35

    def test_per_page_true_pagination(self):
        self._mk_many(5400, 10, "completed")
        resp = self._get("?mode=time&per_page=3&page=1")
        assert resp.status_code == 200
        d1 = resp.json()
        assert d1["total"] == 10
        assert d1["page"] == 1 and d1["per_page"] == 3
        assert len(d1["issues"]) == 3
        assert d1["has_more"] is True
        resp = self._get("?mode=time&per_page=3&page=4")
        d4 = resp.json()
        assert len(d4["issues"]) == 1
        assert d4["has_more"] is False
        pages = []
        for pg in (1, 2, 3, 4):
            r = self._get(f"?mode=time&per_page=3&page={pg}")
            pages.extend([i["issue_number"] for i in r.json()["issues"]])
        assert pages == sorted(pages, reverse=True)
        assert len(set(pages)) == 10

    def test_pagination_enrichment_scoped_correctly(self):
        self._mk_many(5500, 5, "processing")
        with db_lock:
            c = db.cursor()
            for i in (5500, 5501, 5502, 5503, 5504):
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (self.P_REPO_KEY, f"#{i}", "issue_opened", "issue", f"Real {i}", f"Sum {i}", "completed"))
            db.commit()
        resp = self._get("?mode=time&per_page=2&page=1")
        d = resp.json()
        assert d["total"] == 5 and len(d["issues"]) == 2
        for it in d["issues"]:
            assert it["events_count"] == 1
            assert it["latest_event"]["title"] == f"Real {it['issue_number']}"

    def test_pagination_pr_cards_only_on_first_page(self):
        self._mk_many(5600, 4, "completed")
        with db_lock:
            c = db.cursor()
            for pr in (11, 12):
                c.execute(
                    "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (self.P_REPO_KEY, f"#pr_{pr}_scene-x", "note_hook_pr", "qa",
                     f"PR #{pr} review", f"Sum pr{pr}", "completed"))
            db.commit()
        d1 = self._get("?mode=time&per_page=2&page=1").json()
        assert d1["total"] == 4
        pr_cards = [it for it in d1["issues"] if it.get("is_pr_event")]
        assert len(pr_cards) == 2, "第 1 页应混入 PR 伪卡片"
        assert len([it for it in d1["issues"] if not it.get("is_pr_event")]) == 2
        assert d1["has_more"] is True
        d2 = self._get("?mode=time&per_page=2&page=2").json()
        assert not [it for it in d2["issues"] if it.get("is_pr_event")], "第 2 页不应重复 PR 伪卡片"
        assert len(d2["issues"]) == 2
        assert d2["has_more"] is False

from src.domains.mgmt.auth import grape_account_db

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "data", "test_sessions.db")

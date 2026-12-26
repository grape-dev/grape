import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.kernel.auth_sdk import auth_token
from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

REDACTION_SAMPLE = (
    "mail alice@example.com tel 13800138000 id 11010519491231002X "
    "card 6222020200001234567 Bearer abcdef1234567890 "
    "ghp_AbCdEf1234567890 sk-1234567890abcdef glpat-abcdef123456 "
    "grape_abcdef123456 tk_abcdef123456 "
    "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U "
    "password=hunter2 clone https://u:pw@gitcode.com/o/r.git "
    "path /root/deploy/.env ip 203.0.113.100"
)
REDACTION_SECRETS = (
    "alice@example.com", "13800138000", "11010519491231002X",
    "6222020200001234567", "abcdef1234567890", "AbCdEf1234567890",
    "1234567890abcdef", "abcdef123456", "eyJhbGciOiJIUzI1NiJ9",
    "dozjgNryP4J3jVmNHl0w5N", "hunter2", "u:pw@",
    "/root/deploy", "203.0.113.100",
)


def _user():
    return grape_account_db.create_grape_account(
        f"vfb_{uuid.uuid4().hex[:6]}", email=None, password="pw")


def _jwt(user):
    return create_access_token(user["id"], user["username"],
                               grape_account_db.get_token_version(user["id"]))


def _admin_jwt():
    from src.domains.mgmt.admin.db import get_admin_token_version
    name = f"adm_vfb_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, get_admin_token_version(aid), "", "admin"), aid


def _session_token(repo_key="gitcode:o/r", agent_type="coding", session_key=None):
    return auth_token.issue_session_token(
        session_key=session_key or f"task-{uuid.uuid4().hex[:6]}",
        repo_key=repo_key, agent_type=agent_type, user_id=0)


def _cleanup(*fids):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        db.commit()


def _row(fid):
    with db_lock:
        return db.execute(
            "SELECT app_id, origin, source, repo_key, title, description, is_deleted, "
            "issue_url, issue_number, category, fail_summary FROM user_feedback WHERE id=?",
            (fid,)).fetchone()


class TestVoiceSubmit:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)

    def _submit(self, hdr=None, **kw):
        body = {"category": kw.pop("category", "bug"),
                "title": kw.pop("title", f"voice-{uuid.uuid4().hex[:6]}"),
                "description": kw.pop("description", "用户原话")}
        body.update(kw)
        return client.post("/api/feedback", json=body, headers=hdr or self.hdr)

    def test_voice_stores_app_id_origin_repo_key_and_auto_source(self):
        r = self._submit(app_id="grape-kit", origin="client_telemetry",
                         repo_key="gitcode:grape-dev/grape-kit")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        assert r.json()["app_id"] == "grape-kit"
        assert r.json()["origin"] == "client_telemetry"
        row = _row(fid)
        assert row[0] == "grape-kit"
        assert row[1] == "client_telemetry"
        assert row[2] == "user"
        assert row[3] == "gitcode:grape-dev/grape-kit"
        assert row[7] == "" and row[8] == ""

    def test_voice_requires_explicit_non_empty_repo_key(self):
        for bad in ("", "   "):
            r = self._submit(app_id="grape-kit", origin="manual_form", repo_key=bad)
            assert r.status_code == 400, r.text
        r = self._submit(app_id="grape-dsh", origin="conversation")
        assert r.status_code == 400, r.text

    def test_voice_rejects_invalid_app_id_origin_or_kind(self):
        for kw in (
            {"app_id": "unknown-app", "origin": "manual_form",
             "repo_key": "gitcode:o/r"},
            {"app_id": "grape-kit", "origin": "unknown-origin",
             "repo_key": "gitcode:o/r"},
            {"app_id": "grape-kit", "origin": "manual_form",
             "repo_key": "gitcode:o/r", "kind": "unknown-kind"},
        ):
            r = self._submit(**kw)
            assert r.status_code == 400, (kw, r.text)

    def test_voice_kind_maps_to_category_and_invalid_kind_rejected(self):
        for kind, want in (("complaint", "other"), ("wish", "suggestion"),
                           ("error_report", "bug")):
            r = self._submit(app_id="grape-dsh", origin="conversation",
                             repo_key="gitcode:o/r", category="question", kind=kind)
            assert r.status_code == 200, r.text
            fid = r.json()["id"]
            self.fids.append(fid)
            assert _row(fid)[9] == want, kind
        r = self._submit(app_id="grape-dsh", origin="conversation",
                         repo_key="gitcode:o/r", kind="bad")
        assert r.status_code == 400, r.text

    def test_voice_body_redacted_and_no_fail_summary(self):
        r = self._submit(title=REDACTION_SAMPLE, description=REDACTION_SAMPLE,
                         app_id="grape-cli", origin="conversation",
                         repo_key="gitcode:o/r")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        row = _row(fid)
        stored = (row[4] or "") + "\n" + (row[5] or "")
        for secret in REDACTION_SECRETS:
            assert secret not in stored, f"unredacted secret leaked: {secret}"
        assert "[REDACTED]" in stored
        assert row[10] == ""

    def test_plain_feedback_keeps_empty_voice_fields(self):
        r = self._submit(title="普通反馈")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        row = _row(fid)
        assert row[0] == "" and row[1] == ""

    def test_voice_agent_not_blocked_by_per_task_limit_and_not_counted(self):
        sk = f"voice-task-{uuid.uuid4().hex[:6]}"
        tk = _session_token(repo_key="gitcode:o/r", session_key=sk)
        hdr = {"Authorization": f"Bearer {tk}"}
        for i in range(2):
            r = self._submit(hdr, app_id="grape-kit", origin="conversation",
                             repo_key="gitcode:o/r", title=f"voice-{i}")
            assert r.status_code == 200, r.text
            self.fids.append(r.json()["id"])
        for i in range(2):
            r = self._submit(hdr, title=f"normal-{i}")
            assert r.status_code == 200, r.text
            self.fids.append(r.json()["id"])
        r = self._submit(hdr, title="normal-over-limit")
        assert r.status_code == 429, r.text

    def test_agent_voice_explicit_repo_key_overrides_token_repo(self):
        tk = _session_token(repo_key="gitcode:token-repo/a")
        hdr = {"Authorization": f"Bearer {tk}"}
        r = self._submit(hdr, app_id="grape-kit", origin="conversation",
                         repo_key="gitcode:explicit-repo/b")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        row = _row(fid)
        assert row[2] == "agent"
        assert row[3] == "gitcode:explicit-repo/b"
        import src.api.feedback_issue_converter as conv
        from unittest import mock
        with mock.patch.object(conv, "_create_provider_issue",
                               return_value={"number": 7, "url": "u7"}) as m, \
             mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
             mock.patch.object(conv, "_repo_target",
                               return_value=("gitcode", "explicit-repo", "b")) as rt, \
             mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
            conv.convert_pending_feedback(limit=100)
        rt.assert_called_once_with("gitcode:explicit-repo/b")
        assert m.call_count == 1
        r2 = self._submit(hdr, app_id="grape-kit", origin="conversation")
        assert r2.status_code == 400, r2.text


class TestVoiceDelete:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)

    def _submit(self, **kw):
        body = {"category": "bug", "title": f"del-{uuid.uuid4().hex[:6]}",
                "description": "原话", "app_id": "grape-kit",
                "origin": "client_telemetry"}
        body.update(kw)
        return client.post("/api/feedback", json=body, headers=self.hdr)

    def test_withdraw_unconverted_voice_returns_status_and_blocks_conversion(self):
        r = self._submit(repo_key="gitcode:o/r")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        r2 = client.delete(f"/api/feedback/{fid}", headers=self.hdr)
        assert r2.status_code == 200, r2.text
        data = r2.json()
        assert data["success"] is True
        assert data["status"] == "withdrawn"
        assert data["withdrawn"] is True
        assert data["deleted"] is True
        assert data["converted"] is False
        assert data["issue_created"] is False
        assert data["issue_kept"] is False
        assert data["issue_retained"] is False
        assert data["issue_closed"] is False
        row = _row(fid)
        assert row[6] == 1
        assert (row[4] or "") == "" and (row[5] or "") == ""

        import src.api.feedback_issue_converter as conv
        from unittest import mock
        with mock.patch.object(conv, "_create_provider_issue") as m, \
             mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
             mock.patch.object(conv, "_repo_target", return_value=("gitcode", "o", "r")):
            conv.convert_pending_feedback(limit=20)
        assert not m.called

    def test_withdraw_converted_voice_keeps_issue(self):
        from unittest import mock
        import src.api.feedback_issue_converter as conv
        r = self._submit(repo_key="gitcode:o/r")
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        self.fids.append(fid)
        with mock.patch.object(conv, "_create_provider_issue",
                               return_value={"number": 321, "url": "https://gitcode.com/o/r/issues/321"}) as m, \
             mock.patch.object(conv, "_repo_bot_token", return_value="B"), \
             mock.patch.object(conv, "_repo_target", return_value=("gitcode", "o", "r")), \
             mock.patch.object(conv, "_find_existing_open_issue", return_value=None):
            conv.convert_pending_feedback(limit=20)
        assert m.call_count == 1
        r2 = client.delete(f"/api/feedback/{fid}", headers=self.hdr)
        assert r2.status_code == 200, r2.text
        data = r2.json()
        assert data["status"] == "withdrawn"
        assert data["converted"] is True
        assert data["issue_created"] is True
        assert data["issue_kept"] is True
        assert data["issue_retained"] is True
        assert data["issue_closed"] is False
        assert data["issue_number"] or data["issue_url"]
        with mock.patch.object(conv, "_create_provider_issue") as m2:
            conv.convert_pending_feedback(limit=20)
        assert not m2.called


class TestVoiceFiltersAndReturns:
    def setup_method(self):
        self.user = _user()
        self.hdr = {"Authorization": f"Bearer {_jwt(self.user)}"}
        self.admin_token, self.admin_id = _admin_jwt()
        self.admin_hdr = {"Authorization": f"Bearer {self.admin_token}"}
        self.fids = []

    def teardown_method(self):
        _cleanup(*self.fids)
        with db_lock:
            db.execute("DELETE FROM admin_accounts WHERE id=?", (self.admin_id,))
            db.commit()

    def _submit(self, **kw):
        body = {"category": "bug", "title": f"flt-{uuid.uuid4().hex[:6]}",
                "description": "filter desc"}
        body.update(kw)
        r = client.post("/api/feedback", json=body, headers=self.hdr)
        assert r.status_code == 200, r.text
        self.fids.append(r.json()["id"])
        return r.json()["id"]

    def test_mine_filters_and_returns_app_id_origin(self):
        f1 = self._submit(app_id="grape-kit", origin="client_telemetry",
                          repo_key="gitcode:o/r")
        f2 = self._submit(title="普通反馈")
        body = client.get("/api/feedback/mine", headers=self.hdr,
                          params={"app_id": "grape-kit"}).json()
        ids = [it["id"] for it in body["items"]]
        assert f1 in ids and f2 not in ids
        assert body["total"] == len(body["items"])
        item = next(it for it in body["items"] if it["id"] == f1)
        assert item["app_id"] == "grape-kit"
        assert item["origin"] == "client_telemetry"
        body2 = client.get("/api/feedback/mine", headers=self.hdr,
                           params={"origin": "client_telemetry"}).json()
        assert [it["id"] for it in body2["items"]] == [f1]

    def test_list_filters_and_returns_app_id_origin(self):
        f1 = self._submit(app_id="grape-cli", origin="manual_form",
                          repo_key="gitcode:o/r")
        f2 = self._submit(app_id="grape-kit", origin="conversation",
                          repo_key="gitcode:o/r")
        r = client.get("/api/feedback/list", headers=self.admin_hdr,
                       params={"app_id": "grape-cli"})
        assert r.status_code == 200, r.text
        ids = [it["id"] for it in r.json()["items"]]
        assert f1 in ids and f2 not in ids
        item = next(it for it in r.json()["items"] if it["id"] == f1)
        assert item["app_id"] == "grape-cli"
        assert item["origin"] == "manual_form"
        r2 = client.get("/api/feedback/list", headers=self.admin_hdr,
                        params={"origin": "conversation"})
        ids2 = [it["id"] for it in r2.json()["items"]]
        assert f2 in ids2 and f1 not in ids2

    def test_stats_filters_and_returns_app_id_origin(self):
        before = client.get("/api/feedback/stats", headers=self.admin_hdr).json()
        f1 = self._submit(app_id="grape-kit", origin="manual_form",
                          repo_key="gitcode:o/r")
        f2 = self._submit(app_id="grape-kit", origin="manual_form",
                          repo_key="gitcode:o/r")
        body = client.get("/api/feedback/stats", headers=self.admin_hdr,
                          params={"app_id": "grape-kit", "origin": "manual_form"}).json()
        assert body["byAppId"].get("grape-kit") == body["byStatus"]["total"]
        assert body["byOrigin"].get("manual_form") == body["byStatus"]["total"]
        assert body["byStatus"]["open"] == before["byStatus"]["open"] + 2 or body["byStatus"]["total"] >= 2
        all_body = client.get("/api/feedback/stats", headers=self.admin_hdr).json()
        assert all_body["byAppId"].get("grape-kit", 0) >= 2
        assert all_body["byOrigin"].get("manual_form", 0) >= 2
        assert f1 != f2
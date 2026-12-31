import os
import uuid

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from fastapi.testclient import TestClient

from src.api.db_setup import init_database
from src.api.main import app
from src.domains.mgmt.admin.db import get_admin_token_version
from src.domains.mgmt.auth import grape_account_db
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.kernel.session_manager import db, db_lock

init_database()
client = TestClient(app)


def _user():
    return grape_account_db.create_grape_account(
        f"i8546_{uuid.uuid4().hex[:6]}", email=None, password="pw")


def _jwt(user):
    return create_access_token(user["id"], user["username"],
                               grape_account_db.get_token_version(user["id"]))


def _admin_jwt():
    name = f"adm_i8546_{uuid.uuid4().hex[:6]}"
    with db_lock:
        c = db.cursor()
        c.execute("INSERT INTO admin_accounts (username, password_hash, is_super, token_version) "
                  "VALUES (?, '', 1, 0)", (name,))
        db.commit()
        aid = c.lastrowid
    return create_access_token(aid, name, get_admin_token_version(aid), "", "admin"), aid


def _insert_feedback(user_id, **kw):
    cols = ["user_id", "username", "category", "title", "description", "status", "source"]
    vals = [user_id, "", kw.get("category", "bug"),
            kw.get("title", f"i8546-{uuid.uuid4().hex[:6]}"),
            kw.get("description", "desc"), kw.get("status", "open"),
            kw.get("source", "agent")]
    for extra in ("app_id", "origin", "kind", "repo_key", "issue_number", "issue_id"):
        if extra in kw:
            cols.append(extra)
            vals.append(kw[extra])
    with db_lock:
        c = db.cursor()
        c.execute(
            f"INSERT INTO user_feedback ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' for _ in vals)})", tuple(vals))
        db.commit()
        return c.lastrowid


def _cleanup(fids=(), issue_ids=(), repo_keys=(), aids=()):
    with db_lock:
        for fid in fids:
            db.execute("DELETE FROM user_feedback WHERE id=?", (fid,))
        for iid in issue_ids:
            db.execute("DELETE FROM issue WHERE id=?", (iid,))
        for rk in repo_keys:
            db.execute("DELETE FROM events WHERE repo_key=?", (rk,))
        for aid in aids:
            db.execute("DELETE FROM admin_accounts WHERE id=?", (aid,))
        db.commit()


def test_voice_post_persists_and_echoes_origin_kind_and_mine_returns_them(monkeypatch):
    monkeypatch.setattr("src.api.deps.check_repo_access", lambda user, repo_key: None)
    user = _user()
    hdr = {"Authorization": f"Bearer {_jwt(user)}"}
    fids = []
    try:
        r = client.post("/api/feedback", json={
            "category": "question", "title": f"voice-{uuid.uuid4().hex[:6]}",
            "description": "原话", "app_id": "grape-kit",
            "origin": "client_telemetry", "kind": "complaint",
            "repo_key": "gitcode:o/r"}, headers=hdr)
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        fids.append(fid)
        assert r.json()["app_id"] == "grape-kit"
        assert r.json()["origin"] == "client_telemetry"
        assert r.json()["kind"] == "complaint"
        with db_lock:
            row = db.execute(
                "SELECT category, app_id, origin, kind FROM user_feedback WHERE id=?",
                (fid,)).fetchone()
        assert tuple(row) == ("other", "grape-kit", "client_telemetry", "complaint")

        r_plain = client.post("/api/feedback", json={
            "category": "bug", "title": f"plain-{uuid.uuid4().hex[:6]}",
            "description": "普通"}, headers=hdr)
        assert r_plain.status_code == 200, r_plain.text
        plain_fid = r_plain.json()["id"]
        fids.append(plain_fid)
        assert r_plain.json()["kind"] == ""

        mine = client.get("/api/feedback/mine", headers=hdr,
                          params={"size": 100})
        assert mine.status_code == 200, mine.text
        items = {it["id"]: it for it in mine.json()["items"]}
        voice = items[fid]
        assert (voice["app_id"], voice["origin"], voice["kind"]) == (
            "grape-kit", "client_telemetry", "complaint")
        plain = items[plain_fid]
        assert (plain["app_id"], plain["origin"], plain["kind"]) == ("", "", "")
    finally:
        _cleanup(fids)


def test_list_exposes_kind_and_issue_node_derived_from_latest_event():
    user = _user()
    admin_jwt, aid = _admin_jwt()
    repo_key = f"gitcode:issue8546-{uuid.uuid4().hex[:6]}"
    issue_number = uuid.uuid4().int % 900000 + 100000
    fids = []
    issue_ids = []
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
                "title, status, stage) VALUES (?, '', ?, ?, 't', 'active', 'coding')",
                (f"{uuid.uuid4().hex[:8]}", repo_key, issue_number))
            issue_pk = c.lastrowid
            issue_ids.append(issue_pk)
            c.execute(
                "INSERT INTO events (repo_key, event_type, issue_id, agent_type, status) "
                "VALUES (?, 'a2a_event', ?, 'qa', 'completed')",
                (repo_key, f"#{issue_number}"))
            c.execute(
                "INSERT INTO events (repo_key, event_type, issue_id, agent_type, status) "
                "VALUES (?, 'admin_action', ?, 'admin', 'done')",
                (repo_key, f"#{issue_number}"))
            db.commit()

        linked = _insert_feedback(
            user["id"], kind="wish", app_id="grape-dsh", origin="conversation",
            repo_key=repo_key, issue_number=str(issue_number), issue_id=str(issue_pk))
        unlinked = _insert_feedback(user["id"], kind="error_report",
                                    app_id="grape-cli", origin="manual_form")
        fids.extend([linked, unlinked])

        r = client.get("/api/feedback/list", headers={
            "Authorization": f"Bearer {admin_jwt}"}, params={"size": 100})
        assert r.status_code == 200, r.text
        items = {it["id"]: it for it in r.json()["items"]}
        it = items[linked]
        assert it["kind"] == "wish"
        assert it["issue_stage"] == "coding"
        assert it["issue_node"] == "qa"
        assert it["issue_status"] == "active"
        other = items[unlinked]
        assert other["issue_node"] == ""
        assert other["kind"] == "error_report"
    finally:
        _cleanup(fids, issue_ids, (repo_key,), (aid,))


def test_list_issue_node_resolves_across_multiple_repos():
    user = _user()
    admin_jwt, aid = _admin_jwt()
    suffix = uuid.uuid4().hex[:6]
    repo_a = f"gitcode:issue8546a-{suffix}"
    repo_b = f"gitcode:issue8546b-{suffix}"
    num_a = uuid.uuid4().int % 900000 + 100000
    num_b = uuid.uuid4().int % 900000 + 100000
    fids = []
    issue_ids = []
    try:
        with db_lock:
            c = db.cursor()
            pairs = []
            for repo_key, num, agent in ((repo_a, num_a, "coding"),
                                         (repo_b, num_b, "qa")):
                c.execute(
                    "INSERT INTO issue (user_id, assignee, repo_key, issue_number, "
                    "title, status, stage) VALUES (?, '', ?, ?, 't', 'active', 'coding')",
                    (f"{uuid.uuid4().hex[:8]}", repo_key, num))
                issue_pk = c.lastrowid
                issue_ids.append(issue_pk)
                c.execute(
                    "INSERT INTO events (repo_key, event_type, issue_id, agent_type, status) "
                    "VALUES (?, 'a2a_event', ?, ?, 'completed')",
                    (repo_key, f"#{num}", agent))
                pairs.append((repo_key, num, issue_pk))
            db.commit()

        for repo_key, num, issue_pk in pairs:
            fids.append(_insert_feedback(
                user["id"], repo_key=repo_key, issue_number=str(num),
                issue_id=str(issue_pk)))

        r = client.get("/api/feedback/list", headers={
            "Authorization": f"Bearer {admin_jwt}"}, params={"size": 100})
        assert r.status_code == 200, r.text
        items = {it["id"]: it for it in r.json()["items"]}
        assert items[fids[0]]["issue_node"] == "coding"
        assert items[fids[1]]["issue_node"] == "qa"
    finally:
        _cleanup(fids, issue_ids, (repo_a, repo_b), (aid,))


def test_kind_column_probe_failure_retried_next_call(monkeypatch):
    from src.domains.mgmt.routes import feedback as fb
    from src.kernel import ddl_safety

    calls = []

    def _columns(_c, _table):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient db error")
        return {"kind"}

    monkeypatch.setattr(fb, "_KIND_COLUMN_READY", None)
    monkeypatch.setattr(ddl_safety, "table_columns", _columns)
    assert fb._feedback_kind_column_ready() is False
    assert fb._KIND_COLUMN_READY is None
    assert fb._feedback_kind_column_ready() is True
    assert fb._KIND_COLUMN_READY is True


def test_kind_column_add_failure_retried_next_call(monkeypatch):
    from src.domains.mgmt.routes import feedback as fb
    from src.domains.mgmt.migrations import feedback_origin_kind_column as mig
    from src.kernel import ddl_safety

    state = {"cols": set(), "attempts": 0}

    def _columns(_c, _table):
        return set(state["cols"])

    def _add():
        state["attempts"] += 1
        if state["attempts"] == 1:
            raise RuntimeError("transient add error")
        state["cols"].add("kind")

    monkeypatch.setattr(fb, "_KIND_COLUMN_READY", None)
    monkeypatch.setattr(ddl_safety, "table_columns", _columns)
    monkeypatch.setattr(mig, "add_feedback_kind_column", _add)
    assert fb._feedback_kind_column_ready() is False
    assert fb._KIND_COLUMN_READY is None
    assert fb._feedback_kind_column_ready() is True
    assert fb._KIND_COLUMN_READY is True

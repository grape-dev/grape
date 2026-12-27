import os
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from fastapi.testclient import TestClient
from src.api.main import app
from src.kernel.auth_sdk.jwt_utils import create_access_token
from src.domains.mgmt.auth import grape_account_db

client = TestClient(app)

REPO_KEY = "gitcode:o2072/r2072"
OWNER, REPO = "o2072", "r2072"


def _db():
    from src.kernel.session_manager import db, db_lock
    return db, db_lock


def _user():
    import uuid
    u = grape_account_db.create_grape_account(f"o2072_{uuid.uuid4().hex[:6]}", email=None, password="pw")
    return u["id"], u["username"]


def _seed(uid: int) -> dict:
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, org_id) "
            "VALUES (?, ?, ?, 2071, 'str-synced row', 'processing', 0)",
            (uid, "o2072_user", REPO_KEY))
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, org_id) "
            "VALUES (?, ?, ?, 2072, 'int row', 'active', 0)",
            (uid, "o2072_user", REPO_KEY))
        c.execute("INSERT OR REPLACE INTO managed_repos "
                  "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
                  (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        db.commit()
        row = c.execute(
            "SELECT id FROM issue WHERE repo_key=? AND issue_number=2072", (REPO_KEY,)).fetchone()
    return {"repo_key": REPO_KEY, "owner": OWNER, "repo": REPO, "card_id": row[0]}


def _auth(uid: int, uname: str) -> dict:
    return {"Authorization": f"Bearer {create_access_token(uid, uname)}"}


@pytest.fixture()
def seeded():
    uid, uname = _user()
    info = _seed(uid)
    yield uid, uname, info
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        db.commit()


class _StrRowFakeCursor:

    _MAIN_SELECT = "SELECT id, assignee, repo_key, issue_number"

    def __init__(self, inner, injected):
        self._inner = inner
        self._injected = injected
        self._rows = None

    def execute(self, sql, params=None):
        if self._MAIN_SELECT in sql and "FROM issue WHERE" in sql:
            self._rows = self._injected
            return self
        return self._inner.execute(sql, params)

    def fetchall(self):
        if self._rows is not None:
            return self._rows
        return self._inner.fetchall()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_query_tasks_normalizes_string_issue_number(seeded, monkeypatch):
    import src.domains.runtime.issues_center as ic
    db, db_lock = _db()
    uid, uname, info = seeded
    injected = [
        (101, "o2072_user", REPO_KEY, "2071", "str-synced row", "", "conv1", "processing",
         "", "2026-11-12 01:00:00", "", 0, 0, "", "creator", 1, ""),
        (102, "o2072_user", REPO_KEY, 2072, "int row", "", "conv2", "active",
         "", "2026-11-12 02:00:00", "", 0, 0, "", "creator", 1, ""),
    ]

    class _FakeDB:
        def __getattr__(self, name):
            return getattr(db, name)

        def cursor(self):
            return _StrRowFakeCursor(db.cursor(), injected)

    monkeypatch.setattr(ic, "db", _FakeDB())
    out = ic._query_tasks("user_id=?", [uid], "created_at DESC")
    assert out, "应返回注入的 2 行"
    for it in out:
        num = it["issue_number"]
        assert isinstance(num, int), f"issue_number 应归一为 int，实为 {type(num).__name__}: {num!r}"
    assert {it["issue_number"] for it in out} == {2071, 2072}


def test_issues_mine_issue_number_is_int(seeded):
    uid, uname, info = seeded
    r = client.get("/api/issues/mine", headers=_auth(uid, uname))
    assert r.status_code == 200
    issues = r.json()["issues"]
    assert issues, "应至少返回 2 条种子数据"
    for it in issues:
        num = it.get("issue_number")
        assert isinstance(num, int), f"issue_number 应为 int，实为 {type(num).__name__}: {num!r}"
    assert {it["issue_number"] for it in issues} == {2071, 2072}


def test_issues_list_issue_number_is_int(seeded):
    uid, uname, info = seeded
    r = client.get(f"/api/issues/{OWNER}/{REPO}", headers=_auth(uid, uname))
    assert r.status_code == 200
    items = r.json()["issues"]
    assert items
    for it in items:
        assert isinstance(it.get("issue_number"), int), it.get("issue_number")
        if it.get("number") is not None:
            assert isinstance(it["number"], int), it["number"]


def test_issue_status_card_issue_number_is_int(seeded):
    uid, uname, info = seeded
    r = client.get(f"/api/issues/{info['card_id']}/status", headers=_auth(uid, uname))
    assert r.status_code == 200
    assert isinstance(r.json()["issue_number"], int)


def test_issue_detail_number_is_int(seeded):
    uid, uname, info = seeded
    r = client.get(f"/api/issues/{OWNER}/{REPO}/2072", headers=_auth(uid, uname))
    assert r.status_code == 200
    assert isinstance(r.json()["number"], int)



IDENT = "IKSQ4O"


def test_query_tasks_keeps_non_numeric_ident(seeded, monkeypatch):
    import src.domains.runtime.issues_center as ic
    db, db_lock = _db()
    uid, uname, info = seeded
    injected = [
        (103, "o2072_user", REPO_KEY, IDENT, "ident row", "", "conv3", "active",
         "", "2026-11-12 03:00:00", "", 0, 0, "", "creator", 1, ""),
        (104, "o2072_user", REPO_KEY, "2073", "numeric str row", "", "conv4", "active",
         "", "2026-11-12 04:00:00", "", 0, 0, "", "creator", 1, ""),
    ]

    class _FakeDB:
        def __getattr__(self, name):
            return getattr(db, name)

        def cursor(self):
            return _StrRowFakeCursor(db.cursor(), injected)

    monkeypatch.setattr(ic, "db", _FakeDB())
    out = ic._query_tasks("user_id=?", [uid], "created_at DESC")
    nums = {it["issue_number"] for it in out}
    assert nums == {IDENT, 2073}, f"ident 应原样保留、数值字符串应归 int，实为 {nums!r}"


def _insert_ident_row(uid: int) -> int:
    db, db_lock = _db()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status, org_id) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (uid, "o2072_user", REPO_KEY, IDENT, "ident row", "active"))
        db.commit()
        row = c.execute("SELECT id FROM issue WHERE repo_key=? AND issue_number=?",
                        (REPO_KEY, IDENT)).fetchone()
    return row[0]


def test_issue_status_card_keeps_non_numeric_ident(seeded):
    uid, uname, info = seeded
    card_id = _insert_ident_row(uid)
    r = client.get(f"/api/issues/{card_id}/status", headers=_auth(uid, uname))
    assert r.status_code == 200, f"ident 行不应 500，实为 {r.status_code}: {r.text[:200]}"
    assert r.json()["issue_number"] == IDENT


def test_issues_mine_survives_non_numeric_ident(seeded):
    uid, uname, info = seeded
    _insert_ident_row(uid)
    r = client.get("/api/issues/mine", headers=_auth(uid, uname))
    assert r.status_code == 200, f"ident 行拖垮列表页：{r.status_code} {r.text[:200]}"
    nums = [it.get("issue_number") for it in r.json()["issues"]]
    assert IDENT in nums, nums
    for n in nums:
        if n != IDENT:
            assert isinstance(n, int), f"数值行应仍为 int，实为 {type(n).__name__}: {n!r}"

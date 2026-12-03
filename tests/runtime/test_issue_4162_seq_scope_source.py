"""Issue #4162 切片③：seq 跨视图标注（seq_scope / seq_source）。

Seam（公开接口）：
- `GET /api/events/detail/{seq}`（events_detail）：响应 seq_scope=live
- `GET /api/issues/{owner}/{repo}/{number}`（issues_detail）：events 条目 seq_source=live；
  pipeline segments：_pipeline_from_events → live / _pipeline_from_archive → archive
- `GET /api/issues/{owner}/{repo}/{number}/events`（issues_events）：events 条目 seq_source=live

seq 语义：events list/detail 与 issues 视图 events 条目回显的 seq 均为本部署
events 表全局单调序号（live 域）；archive（event.json 档案）pipeline 的 seq 属
另一序列域，标注 seq_source=archive，不得与本地 events.seq 混淆。
"""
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

OWNER, REPO = "issue4162", "seqtagtest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue4162_seq_t"
NUM = "55"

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


def _insert_event(issue_id, status="completed"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, entity_type, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, "issue_opened", "issue", f"evt-{issue_id}", "s", status, "", "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()
    seqs = {
        "first": _insert_event(f"#{NUM}", "completed"),
        "second": _insert_event(f"#{NUM}", "completed"),
    }
    yield seqs
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


DETAIL_URL = f"/api/events/detail/{{seq}}"
ISSUE_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
ISSUE_EVENTS_URL = f"{ISSUE_URL}/events"


class TestEventsDetailSeqScope:
    def test_detail_carries_seq_scope_live(self, _seed):
        r = client.get(DETAIL_URL.format(seq=_seed["first"]), headers=_headers)
        assert r.status_code == 200
        assert r.json()["seq_scope"] == "live"


class TestIssuesEventsSeqSource:
    def test_issues_events_entries_tagged_live(self, _seed):
        r = client.get(ISSUE_EVENTS_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert d["total"] == 2
        for ev in d["events"]:
            assert ev["seq_source"] == "live"
        for seg in d["segments"]:
            assert seg["seq_source"] == "live"

    def test_issue_detail_events_tagged_live(self, _seed):
        r = client.get(ISSUE_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        assert len(d["events"]) == 2
        for ev in d["events"]:
            assert ev["seq_source"] == "live"

    def test_issue_detail_pipeline_segments_tagged_live_when_from_events(self, _seed):
        # 无 archive 档案时 detail pipeline 走 _pipeline_from_events → seq_source=live
        r = client.get(ISSUE_URL, headers=_headers)
        assert r.status_code == 200
        for seg in r.json()["pipeline"]["segments"]:
            assert seg["seq_source"] == "live"

    def test_issue_detail_pipeline_segments_tagged_archive_when_from_archive(self, _seed, monkeypatch):
        # Issue #5378：archive 与 live 并存时不再 archive 短路，默认跨域合并——
        # archive 段与 live 段各自保留 seq_source，两序列域并存且可区分。
        _arch = {
            "issue": {"number": int(NUM)},
            "summary": "arch summary",
            "status": "completed",
            "pipeline": [
                {"seq": 1, "agent": "vod", "event_type": "issue_opened", "status": "completed",
                 "runtime": "", "skill": "", "output": {}},
                {"seq": 2, "agent": "issue", "event_type": "issue_comment", "status": "completed",
                 "runtime": "", "skill": "", "output": {}},
            ],
        }
        monkeypatch.setattr("src.api.event_archive.load_event_json", lambda rk, num: _arch)
        r = client.get(ISSUE_URL, headers=_headers)
        assert r.status_code == 200
        d = r.json()
        segs = d["pipeline"]["segments"]
        assert len(segs) == 4
        assert [s["seq_source"] for s in segs[:2]] == ["archive", "archive"]
        assert all(s["seq_source"] == "live" for s in segs[2:])
        assert d["pipeline"]["seq_source"] == "merged"
        assert d["pipeline"]["seq_sources"] == ["archive", "live"]
        for ev in d["events"]:
            assert ev["seq_source"] == "live"

    def test_issue_pipeline_endpoint_segments_tagged_live(self, _seed):
        # issues_pipeline 端点：有本地事件走 _pipeline_from_events → live
        r = client.get(f"{ISSUE_URL}/pipeline", headers=_headers)
        assert r.status_code == 200
        for seg in r.json()["segments"]:
            assert seg["seq_source"] == "live"


class TestSeqCrossViewConsistency:
    def test_same_event_same_seq_across_views(self, _seed):
        """同一事件三视图 seq 一致：events detail / issues events / issues detail。"""
        target = _seed["first"]
        det = client.get(DETAIL_URL.format(seq=target), headers=_headers).json()
        assert det["seq"] == target
        evs = client.get(ISSUE_EVENTS_URL, headers=_headers).json()["events"]
        assert sorted(e["seq"] for e in evs) == sorted(_seed.values())
        iss = client.get(ISSUE_URL, headers=_headers).json()
        assert sorted(e["seq"] for e in iss["events"]) == sorted(_seed.values())

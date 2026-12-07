"""Issue #6027：issues detail.pipeline.segments 状态滞后 + events list issue 参数别名。

Seam（公开接口）：
- `GET /api/issues/{owner}/{repo}/{number}`（issues_detail）与其 pipeline 段
- `GET /api/issues/{owner}/{repo}/{number}/pipeline`（issues_pipeline）
- `GET /api/events/{owner}/{repo}`（events_list）

行为约定：
- 跨域合并（archive event.json + live events 表）时，同一 seq **以 live 为权威**：
  archive 快照的 `running` 不得覆盖 live 已落库的 `completed`/`failed`，同一 seq 只出一段。
- 因此同一终态事件在 `issues detail.pipeline.segments[].status` 与 `events list` 中同值。
- `events list` 的 `issue_number` 为 `issue` 的兼容别名（归一化/过滤口径等价）；
  两者同传且归一后不一致 → 400。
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

OWNER, REPO = "issue6027", "seglagtest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue6027_t"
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
    _headers["Authorization"] = f"Bearer {_jwt_access_token(_uid['id'], _uid['username'])}"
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
        for t in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        if _uid:
            c.execute("DELETE FROM grape_accounts WHERE id=?", (_uid["id"],))
            c.execute("DELETE FROM external_identities WHERE grape_user_id=?", (_uid["id"],))
            c.execute("DELETE FROM user_repos WHERE user_id=?", (_uid["id"],))
        db.commit()


def _reset():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        for t in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


def _insert_event(issue_id, status="completed", agent="issue", event_type="a2a_event"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, entity_type, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, issue_id, event_type, agent, f"{agent}-evt", "s", status, "", "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


def _archive_with(seq, status):
    """构造同 seq 的 archive 快照段（模拟写入时点仍 running 的档案）。"""
    return {
        "issue": {"number": int(NUM)},
        "summary": "stale archive snapshot",
        "status": status,
        "pipeline": [
            {"seq": seq, "agent": "issue", "event_type": "a2a_event",
             "status": status, "runtime": "", "skill": "", "output": {}},
        ],
    }


@pytest.fixture(autouse=True)
def _clean():
    _reset()
    yield
    _reset()


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
PIPELINE_URL = f"{DETAIL_URL}/pipeline"
LIST_URL = f"/api/events/{OWNER}/{REPO}"


def _events_list_status(seq):
    r = client.get(LIST_URL, params={"seq": seq}, headers=_headers)
    assert r.status_code == 200, r.text
    for ev in r.json()["events"]:
        if ev["seq"] == seq:
            return ev["status"]
    raise AssertionError(f"seq {seq} not found in events list")


class TestSegmentStatusAuthority:
    def test_same_seq_completed_live_overrides_stale_archive_running(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "completed")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(seq, "running"))
        d = client.get(DETAIL_URL, headers=_headers).json()
        segs = [s for s in d["pipeline"]["segments"] if s["seq"] == seq]
        # 同一 seq 只出一段（archive running 被 live completed 整体替换）
        assert len(segs) == 1
        assert segs[0]["status"] == "completed"
        assert segs[0]["seq_source"] == "live"
        # 与 events list 同 seq 终态一致（修掉「detail running / events completed」滞后）
        assert segs[0]["status"] == _events_list_status(seq)

    def test_same_seq_failed_consistent_across_interfaces(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "failed")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(seq, "running"))
        d = client.get(DETAIL_URL, headers=_headers).json()
        segs = [s for s in d["pipeline"]["segments"] if s["seq"] == seq]
        assert len(segs) == 1
        assert segs[0]["status"] == "failed"
        assert segs[0]["status"] == _events_list_status(seq)

    def test_pipeline_endpoint_matches_detail(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "completed")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(seq, "running"))
        d = client.get(DETAIL_URL, headers=_headers).json()
        p = client.get(PIPELINE_URL, headers=_headers).json()
        d_status = [s["status"] for s in d["pipeline"]["segments"] if s["seq"] == seq]
        p_status = [s["status"] for s in p["segments"] if s["seq"] == seq]
        assert d_status == ["completed"]
        assert p_status == ["completed"]

    def test_archive_only_segment_still_exposed(self, monkeypatch):
        live_seq = _insert_event(f"#{NUM}", "completed")
        arch_seq = live_seq + 1000
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(arch_seq, "completed"))
        d = client.get(DETAIL_URL, headers=_headers).json()
        segs = d["pipeline"]["segments"]
        by_seq = {s["seq"]: s for s in segs}
        assert by_seq[live_seq]["seq_source"] == "live"
        assert by_seq[arch_seq]["seq_source"] == "archive"


class TestSegmentSeqNormalization:
    """Issue #6027 复审：archive 字符串 seq 与 live int seq 须归一去重。"""

    def test_string_archive_seq_merges_with_int_live_seq(self):
        from src.domains.runtime.routes.issues import _merge_live_authoritative_segments
        merged = _merge_live_authoritative_segments(
            [{"seq": "123", "status": "running", "seq_source": "archive"}],
            [{"seq": 123, "status": "completed", "seq_source": "live"}])
        assert len(merged) == 1
        assert merged[0]["status"] == "completed"
        assert merged[0]["seq_source"] == "live"

    def test_unparseable_archive_seq_falls_back_to_raw_value(self):
        from src.domains.runtime.routes.issues import _merge_live_authoritative_segments
        merged = _merge_live_authoritative_segments(
            [{"seq": "legacy-x", "status": "running", "seq_source": "archive"}],
            [{"seq": 123, "status": "completed", "seq_source": "live"}])
        assert len(merged) == 2
        assert {s["status"] for s in merged} == {"running", "completed"}

    def test_string_archive_seq_detail_dedupes_against_live(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "completed")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(str(seq), "running"))
        d = client.get(DETAIL_URL, headers=_headers).json()
        segs = [s for s in d["pipeline"]["segments"] if s["seq"] == seq]
        assert len(segs) == 1
        assert segs[0]["status"] == "completed"
        assert segs[0]["seq_source"] == "live"


class TestEventsIssueNumberAlias:
    def _seed(self):
        a = _insert_event("#101", "completed")
        b = _insert_event("#101", "failed")
        _insert_event("#101", "completed", event_type="a2a_event")
        # PR 关联事件（entity_type='pull_request'）应被 issue 过滤排除
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, entity_type, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (REPO_KEY, "#101", "a2a_event", "coding", "pr-evt", "s", "completed", "pull_request", "{}"))
            db.commit()
        return a, b

    def test_issue_number_alias_equivalent_to_issue(self):
        self._seed()
        r1 = client.get(LIST_URL, params={"issue": "101"}, headers=_headers)
        r2 = client.get(LIST_URL, params={"issue_number": "101"}, headers=_headers)
        assert r1.status_code == 200 and r2.status_code == 200
        d1, d2 = r1.json(), r2.json()
        assert d1["total"] == d2["total"]
        assert [e["seq"] for e in d1["events"]] == [e["seq"] for e in d2["events"]]
        # 同口径：排除 entity_type='pull_request'（#101 共 4 行，PR 关联 1 行被剔除）
        assert d2["total"] == 3

    def test_alias_accepts_hash_forms(self):
        self._seed()
        r1 = client.get(LIST_URL, params={"issue": "#101"}, headers=_headers)
        r2 = client.get(LIST_URL, params={"issue_number": "##101"}, headers=_headers)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["total"] == r2.json()["total"]

    def test_alias_and_issue_same_target_allowed(self):
        self._seed()
        r = client.get(LIST_URL, params={"issue": "101", "issue_number": "#101"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 3

    def test_conflicting_alias_returns_400(self):
        self._seed()
        r = client.get(LIST_URL, params={"issue": "101", "issue_number": "102"}, headers=_headers)
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == 400

    def test_alias_empty_and_zero_return_empty(self):
        self._seed()
        r = client.get(LIST_URL, params={"issue_number": "#0"}, headers=_headers)
        assert r.status_code == 200
        assert r.json()["total"] == 0
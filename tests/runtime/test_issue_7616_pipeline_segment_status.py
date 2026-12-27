"""Issue #7616：issues pipeline 段状态以 events.status 为唯一权威并补来源/时点。

Seam（公开接口）：
- `GET /api/issues/{owner}/{repo}/{number}/pipeline`（issues_pipeline）
- `GET /api/issues/{owner}/{repo}/{number}`（issues_detail）内嵌 pipeline

行为约定：
- segments[].status 取同 seq 的 events.status；事件进入终态后下一次 pipeline 请求即刷新；
- segments[] 带 status_source（live=events.status，无 live 对应的归档段=archive）
  与段级 as_of（与顶层 as_of 同源）；
- live status 为空不覆盖归档状态（archive 段保留原状态，status_source=archive）；
- 回归样本：`<owner>/<repo> #198` / seq=289965（events completed，archive 快照残留 running）。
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

OWNER, REPO = "issue7616", "pipelineauthority"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue7616_t"
NUM = "198"
SAMPLE_SEQ = 289965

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
        c.execute("DELETE FROM events WHERE seq=?", (SAMPLE_SEQ,))
        try:
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        except Exception:
            pass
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
        c.execute("DELETE FROM events WHERE seq=?", (SAMPLE_SEQ,))
        try:
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (REPO_KEY,))
        except Exception:
            pass
        for t in ("issue", "issue_state"):
            try:
                c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
            except Exception:
                pass
        db.commit()


@pytest.fixture(autouse=True)
def _clean():
    _reset()
    yield
    _reset()


def _insert_event(issue_id, status, *, seq=None, agent="coding",
                  event_type="a2a_event", completed_at=""):
    with db_lock:
        c = db.cursor()
        cols = ["repo_key", "issue_id", "event_type", "agent_type", "title",
                "summary", "status", "entity_type", "payload", "completed_at"]
        vals = [REPO_KEY, issue_id, event_type, agent, f"{agent}-evt", "s",
                status, "", "{}", completed_at]
        if seq is not None:
            cols.insert(0, "seq")
            vals.insert(0, seq)
        c.execute(
            f"INSERT INTO events ({','.join(cols)}) "
            f"VALUES ({','.join('?' * len(cols))})",
            tuple(vals))
        row_seq = seq if seq is not None else c.lastrowid
        db.commit()
    return row_seq


def _update_event_status(seq, status, *, completed_at=""):
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE events SET status=?, completed_at=? WHERE seq=?",
                  (status, completed_at, seq))
        db.commit()


def _insert_agent_task(seq, status):
    import uuid
    task_id = f"at-{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
            "issue_id, repo_key, prompt, status) VALUES (?,?,?,?,?,?,?,?)",
            (task_id, "sess", 1, seq, f"#{NUM}", REPO_KEY, "", status))
        db.commit()
    return task_id


def _archive_with(seq, status):
    return {
        "issue": {"number": int(NUM)},
        "summary": "stale archive snapshot",
        "status": status,
        "pipeline": [
            {"seq": seq, "agent": "coding", "event_type": "a2a_event",
             "status": status, "runtime": "", "skill": "", "output": {}},
        ],
    }


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
PIPELINE_URL = f"{DETAIL_URL}/pipeline"


class TestPipelineSegmentStatusAuthority:
    def test_terminal_refresh_updates_segment_on_next_pipeline_request(self):
        seq = _insert_event(f"#{NUM}", "running")
        first = client.get(PIPELINE_URL, headers=_headers).json()
        seg = [s for s in first["segments"] if s["seq"] == seq][0]
        assert seg["status"] == "running"
        assert seg["status_source"] == "events.status"
        assert seg["as_of"] == first["as_of"]

        for terminal in ("completed", "failed", "skipped"):
            _update_event_status(seq, terminal)
            after = client.get(PIPELINE_URL, headers=_headers).json()
            seg = [s for s in after["segments"] if s["seq"] == seq][0]
            assert seg["status"] == terminal
            assert seg["status_source"] == "events.status"
            assert seg["as_of"] == after["as_of"]

    def test_sample_seq_289965_snapshot_residue_uses_events_status(self, monkeypatch):
        _insert_event(f"#{NUM}", "completed", seq=SAMPLE_SEQ,
                      completed_at="2026-12-19T09:19:56+00:00")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(SAMPLE_SEQ, "running"))
        # merged/auto：archive 快照 running 必须被 live completed 覆盖
        p = client.get(PIPELINE_URL, headers=_headers).json()
        segs = [s for s in p["segments"] if s["seq"] == SAMPLE_SEQ]
        assert len(segs) == 1
        assert segs[0]["status"] == "completed"
        assert segs[0]["status_source"] == "events.status"
        assert segs[0]["seq_source"] == "live"
        assert segs[0]["as_of"] == p["as_of"]
        # detail 内嵌 pipeline 与 /pipeline 同口径
        d = client.get(DETAIL_URL, headers=_headers).json()
        dseg = [s for s in d["pipeline"]["segments"] if s["seq"] == SAMPLE_SEQ][0]
        assert (dseg["status"], dseg["status_source"]) == (
            segs[0]["status"], segs[0]["status_source"])
        assert dseg["as_of"] == d["pipeline"]["as_of"]

    def test_archive_only_segment_keeps_archive_source_without_fabricating(self, monkeypatch):
        live_seq = _insert_event(f"#{NUM}", "completed")
        archive_seq = SAMPLE_SEQ + 1000
        archive = _archive_with(archive_seq, "running")
        archive["pipeline"].insert(0, {
            "seq": live_seq, "agent": "coding", "event_type": "a2a_event",
            "status": "running", "runtime": "", "skill": "", "output": {}})
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: archive)
        # 显式 archive 域：live 同 seq 仍以 events.status 为权威；无 live 的历史段保留归档口径
        p = client.get(f"{PIPELINE_URL}?seq_domain=archive", headers=_headers).json()
        by_seq = {s["seq"]: s for s in p["segments"]}
        assert by_seq[live_seq]["status"] == "completed"
        assert by_seq[live_seq]["status_source"] == "events.status"
        assert by_seq[live_seq]["seq_source"] == "archive"
        assert by_seq[live_seq]["as_of"] == p["as_of"]
        assert by_seq[archive_seq]["status"] == "running"
        assert by_seq[archive_seq]["status_source"] == "archive"
        assert by_seq[archive_seq]["as_of"] == p["as_of"]

    def test_empty_live_status_keeps_archive_segment_status(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(seq, "running"))
        p = client.get(f"{PIPELINE_URL}?seq_domain=archive", headers=_headers).json()
        seg = [s for s in p["segments"] if s["seq"] == seq][0]
        assert seg["status"] == "running"
        assert seg["status_source"] == "archive"
        assert seg["seq_source"] == "archive"

    def test_empty_live_status_keeps_archive_on_default_merged_domain(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(seq, "running"))
        # 默认 auto/merged：空 live status 不得抹掉 archive 的 running
        p = client.get(PIPELINE_URL, headers=_headers).json()
        segs = [s for s in p["segments"] if s["seq"] == seq]
        assert len(segs) == 1
        assert segs[0]["status"] == "running"
        assert segs[0]["status_source"] == "archive"
        assert segs[0]["seq_source"] == "archive"
        assert segs[0]["as_of"] == p["as_of"]

    def test_archive_domain_status_override_syncs_terminal_fields(self, monkeypatch):
        seq = _insert_event(f"#{NUM}", "completed",
                            completed_at="2026-12-19T09:19:56+00:00")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_with(seq, "running"))
        p = client.get(f"{PIPELINE_URL}?seq_domain=archive", headers=_headers).json()
        seg = [s for s in p["segments"] if s["seq"] == seq][0]
        assert seg["status"] == "completed"
        assert seg["status_source"] == "events.status"
        # 状态被 live 覆盖后，段级派生终态字段必须同步，不能残留 running 的 terminal=false
        assert seg["terminal"] is True
        assert seg["finish_reason"] == "completed"
        assert seg["output"]["terminal"] is True
        assert seg["output"]["finish_reason"] == "completed"

    def test_detail_pipeline_uses_raw_events_status_not_task_fallback(self):
        seq = _insert_event(f"#{NUM}", "")
        _insert_agent_task(seq, "completed")
        p = client.get(PIPELINE_URL, headers=_headers).json()
        pseg = [s for s in p["segments"] if s["seq"] == seq][0]
        assert pseg["status"] == ""
        d = client.get(DETAIL_URL, headers=_headers).json()
        dseg = [s for s in d["pipeline"]["segments"] if s["seq"] == seq][0]
        # detail 的 events[] 任务兜底不得反灌内嵌 pipeline
        assert dseg["status"] == pseg["status"]
        assert dseg["status_source"] == pseg["status_source"]
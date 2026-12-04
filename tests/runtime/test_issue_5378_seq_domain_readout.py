"""Issue #5378：issues detail/pipeline 读数域 + 读数时点 + 跨域合并/mismatch。

Seam（公开接口）：
- `GET /api/issues/{owner}/{repo}/{number}`（issues_detail）
- `GET /api/issues/{owner}/{repo}/{number}/pipeline`（issues_pipeline）

行为约定：
- live（events 表，如 158xxx）与 archive（event.json 档案，如 35xxx）并存时，
  默认 auto 走跨域合并（segments 各自保留 `seq_source`，顶层 `seq_source=merged`），
  不再 archive 短路覆盖 live；detail 与 pipeline 同口径。
- 顶层/ pipeline 均带 `as_of`（读数时点）与 `latest_seq`（所读域最新序号）。
- 显式 `seq_domain=archive` 且仍有 live 事件时输出 `seq_domain_mismatch`。
- 复现 external-project#87：detail 单次读数即可看到 live coding 段 → 判定 Issue→Coding 已发生。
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

OWNER, REPO = "issue5378", "seqdomaintest"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue5378_seq_t"
NUM = "87"

client = TestClient(app)

_uid = None
_headers = {}
_ARCHIVE_LATEST = 35111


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
        for t in ("events", "managed_repos", "user_repos"):
            c.execute(f"DELETE FROM {t} WHERE repo_key=?", (REPO_KEY,))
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


def _insert_event(agent, status="completed"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status, entity_type, payload) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (REPO_KEY, f"#{NUM}", "a2a_event", agent, f"{agent}-evt", f"{agent} done",
             status, "", "{}"))
        seq = c.lastrowid
        db.commit()
    return seq


def _seed_live_coding():
    """live 域：vod 已流转到 coding（复现 Issue→Coding 已发生）。"""
    vod = _insert_event("vod", "completed")
    coding = _insert_event("coding", "completed")
    return vod, coding


def _archive_json():
    return {
        "issue": {"number": int(NUM)},
        "summary": "stale archive vod-only",
        "status": "completed",
        "pipeline": [
            {"seq": _ARCHIVE_LATEST - 20, "agent": "vod", "event_type": "issue_opened",
             "status": "completed", "runtime": "", "skill": "", "output": {}},
            {"seq": _ARCHIVE_LATEST, "agent": "vod", "event_type": "issue_comment",
             "status": "completed", "runtime": "", "skill": "", "output": {}},
        ],
    }


@pytest.fixture(autouse=True)
def _clean():
    _reset()
    yield
    _reset()


DETAIL_URL = f"/api/issues/{OWNER}/{REPO}/{NUM}"
PIPELINE_URL = f"{DETAIL_URL}/pipeline"


class TestDetailReadout:
    def test_auto_merges_live_and_archive_and_exposes_timing(self, monkeypatch):
        vod, coding = _seed_live_coding()
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_json())
        d = client.get(DETAIL_URL, headers=_headers).json()
        p = d["pipeline"]
        assert p["seq_source"] == "merged"
        assert p["seq_sources"] == ["archive", "live"]
        assert p["latest_seq"] == coding
        assert p["live_latest_seq"] == coding
        assert p["archive_latest_seq"] == _ARCHIVE_LATEST
        assert p["as_of"]
        # 复现 external-project#87：单一读数即可见 live coding 段。
        assert any(s["agent"] == "coding" and s["seq_source"] == "live"
                   for s in p["segments"])
        # 顶层读数时点/域标注
        assert d["seq_source"] == "live"
        assert d["latest_seq"] == coding
        assert d["as_of"]
        assert d["seq_domain_mismatch"] is False

    def test_archive_only_has_archive_readout(self, monkeypatch):
        from src.api.session_store import set_issue_stage
        set_issue_stage(REPO_KEY, f"#{NUM}", "coding", "coding", assignee="grape_bot")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_json())
        d = client.get(DETAIL_URL, headers=_headers).json()
        p = d["pipeline"]
        assert p["seq_source"] == "archive"
        assert p["seq_sources"] == ["archive"]
        assert p["latest_seq"] == _ARCHIVE_LATEST
        assert p["live_latest_seq"] is None
        assert d["seq_domain_mismatch"] is False
        # Issue #5378 复审：无 live 事件时顶层 seq_source 跟随实际读数域（archive），
        # 不得出现 `seq_source=live` 却回落 archive 序号的语义矛盾。
        assert d["seq_source"] == "archive"
        assert d["latest_seq"] == _ARCHIVE_LATEST


class TestPipelineReadout:
    def test_pipeline_matches_detail_merged_readout(self, monkeypatch):
        _seed_live_coding()
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_json())
        d = client.get(PIPELINE_URL, headers=_headers).json()
        assert d["seq_source"] == "merged"
        assert d["seq_sources"] == ["archive", "live"]
        assert d["as_of"]
        assert any(s["agent"] == "coding" and s["seq_source"] == "live"
                   for s in d["segments"])
        assert d["seq_domain_mismatch"] is False

    def test_explicit_archive_flags_mismatch_against_live(self, monkeypatch):
        _seed_live_coding()
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_json())
        d = client.get(f"{PIPELINE_URL}?seq_domain=archive", headers=_headers).json()
        assert d["seq_source"] == "archive"
        assert d["seq_sources"] == ["archive"]
        assert all(s["seq_source"] == "archive" for s in d["segments"])
        assert d["seq_domain_mismatch"] is True
        assert "archive_read_domain_excludes_live_events" in d["seq_domain_mismatch_reasons"]

    def test_explicit_live_domain_ignores_archive(self, monkeypatch):
        _seed_live_coding()
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_json())
        d = client.get(f"{PIPELINE_URL}?seq_domain=live", headers=_headers).json()
        assert d["seq_source"] == "live"
        assert d["seq_sources"] == ["live"]
        assert all(s["seq_source"] == "live" for s in d["segments"])
        assert d["archive_latest_seq"] == _ARCHIVE_LATEST
        assert d["seq_domain_mismatch"] is False

    def test_explicit_archive_without_archive_does_not_fall_back_to_live(self, monkeypatch):
        # Issue #5378 复审：所选域为空 ⇒ latest_seq=None，不得串用另一域序号。
        _seed_live_coding()
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: None)
        d = client.get(f"{PIPELINE_URL}?seq_domain=archive", headers=_headers).json()
        assert d["seq_source"] == "archive"
        assert d["seq_sources"] == []
        assert d["segments"] == []
        assert d["latest_seq"] is None
        assert d["live_latest_seq"] is not None

    def test_explicit_live_without_live_does_not_fall_back_to_archive(self, monkeypatch):
        from src.api.session_store import set_issue_stage
        set_issue_stage(REPO_KEY, f"#{NUM}", "coding", "coding", assignee="grape_bot")
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: _archive_json())
        d = client.get(f"{PIPELINE_URL}?seq_domain=live", headers=_headers).json()
        assert d["seq_source"] == "live"
        assert d["seq_sources"] == []
        assert d["segments"] == []
        assert d["latest_seq"] is None
        assert d["archive_latest_seq"] == _ARCHIVE_LATEST


class TestVcsFallbackReadout:
    """Issue #5378 复审：[HARD] VCS 兜底出口与主路径同口径。"""

    def _fallback(self, monkeypatch, archive):
        from src.domains.runtime.routes import issues as issues_mod

        orig = issues_mod._group_events_by_issue
        calls = {"n": 0}

        def _flaky(repo_keys, numbers=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return issues_mod.IssueEventGroups(read_failed=True)
            return orig(repo_keys, numbers=numbers)

        monkeypatch.setattr(issues_mod, "_group_events_by_issue", _flaky)
        monkeypatch.setattr(
            issues_mod, "_vcs_issue_lookup",
            lambda owner, repo, number, user: {
                "provider": "gitcode",
                "issue": {"id": 1, "number": int(NUM), "title": "vcs fallback"}})
        monkeypatch.setattr("src.api.event_archive.load_event_json",
                            lambda rk, num: archive)

    def test_fallback_events_and_pipeline_tag_live(self, monkeypatch):
        _seed_live_coding()
        self._fallback(monkeypatch, None)
        d = client.get(DETAIL_URL, headers=_headers).json()
        assert d["source"] == "vcs"
        assert d["events"] and all(ev["seq_source"] == "live" for ev in d["events"])
        assert d["pipeline"]["seq_source"] == "live"
        assert d["pipeline"]["latest_seq"] == d["events"][-1]["seq"]

    def test_fallback_honours_explicit_seq_domain(self, monkeypatch):
        _seed_live_coding()
        self._fallback(monkeypatch, _archive_json())
        d = client.get(f"{DETAIL_URL}?seq_domain=archive", headers=_headers).json()
        assert d["source"] == "vcs"
        assert d["pipeline"]["seq_source"] == "archive"
        assert d["pipeline"]["seq_sources"] == ["archive"]
        assert d["pipeline"]["latest_seq"] == _ARCHIVE_LATEST
        assert d["pipeline"]["seq_domain_mismatch"] is True
        assert all(ev["seq_source"] == "live" for ev in d["events"])

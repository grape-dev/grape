"""Issue #7460：纯 VCS Issue（存在但无需求卡片）的 detail/events 结构化语义。

生产现象：`grape issues detail` 对无需求卡片的 Issue 返回 rc=0 且卡片字段全空，
`grape issues events` 无结构化错误/空事件语义，调用方无法区分「无卡片」「不存在」
「查询失败」三态。

Seam：HTTP 路由层（TestClient），VCS 外呼在既有 seam（`_vcs_issue_lookup` /
`event_pipeline.fetch_issue_via_vcs`）处 patch，不外呼真实平台。

覆盖：
- VCS 侧存在但无卡片：detail 200 + `code=not_requirement_card`（卡片字段仍可读）；
  events 200 空事件流 + `code=not_requirement_card` + `source=vcs`，stdout 恒合法 JSON
- 仅内部事件命中、无 `issue` 卡片行：detail/events 同样标注 `not_requirement_card`（ledger 来源，空/非空事件流）
- 仅 issue_state 兜底行、无 `issue` 卡片行：events 空事件流同样标注 `source=ledger`
- VCS 明确不存在：detail/events 均 404 `error_code=issue_not_found`
- 存在性无法核实（查询失败）：detail/events 均 404 `error_code=internal_sync_missing`
- #6168 不回退：已登记卡片无事件仍返回 200 空事件流（source=ledger，无卡片缺失 code）
- 正常路径：已登记卡片 + 事件，detail/events 结构不变
"""
import json
import os
import sys
import uuid

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.domains.mgmt.auth import grape_account_db
from src.kernel.session_manager import db, db_lock

client = TestClient(app)

OWNER, REPO = "issue7460", "cards"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
USERNAME = "issue7460_user"

_uid = None
_headers = {}


def _jwt_access_token(user_id, username):
    from src.domains.mgmt.auth.grape_account_db import get_token_version
    from src.kernel.auth_sdk.jwt_utils import create_access_token
    return create_access_token(user_id, username, get_token_version(user_id))


def setup_module():
    global _uid
    from src.api.db_setup import init_database
    init_database()
    _uid = grape_account_db.create_grape_account(
        USERNAME, email=None, password=uuid.uuid4().hex)
    if not _uid:
        _uid = grape_account_db.get_grape_account_by_username(USERNAME)
    _headers["Authorization"] = f"Bearer {_jwt_access_token(_uid['id'], _uid['username'])}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT OR REPLACE INTO managed_repos "
            "(repo_key, repo_owner, repo_name, full_name) VALUES (?,?,?,?)",
            (REPO_KEY, OWNER, REPO, f"{OWNER}/{REPO}"))
        c.execute(
            "INSERT OR REPLACE INTO user_repos (user_id, repo_key, is_join, is_admin) VALUES (?,?,1,1)",
            (_uid["id"], REPO_KEY))
        db.commit()
    _cleanup()


def teardown_module():
    _cleanup()
    if _uid:
        grape_account_db.soft_delete_account(_uid["id"])
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM managed_repos WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM user_repos WHERE repo_key=?", (REPO_KEY,))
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


@pytest.fixture(autouse=True)
def _clean():
    _cleanup()
    yield
    _cleanup()


def _insert_card(number, title="", status="active"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?,?,?,?,?,?)",
            (_uid["id"], "grape_bot", REPO_KEY, str(number), title, status))
        db.commit()


def _insert_event(number, title="event title"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO events (repo_key, issue_id, event_type, agent_type, title, summary, status) "
            "VALUES (?,?,?,?,?,?,?)",
            (REPO_KEY, f"#{number}", "issue_opened", "vod", title, "s", "completed"))
        db.commit()


def _insert_issue_state(number, stage="vod", owner_agent="vod"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue_state (repo_key, issue_id, stage, owner_agent) VALUES (?,?,?,?)",
            (REPO_KEY, f"#{number}", stage, owner_agent))
        db.commit()


def _hosted_issue(number, title="外部托管仓存量需求"):
    return {"provider": "gitcode",
            "issue": {"id": 7460000 + int(number), "number": int(number),
                      "title": title, "state": "open",
                      "user": {"login": "someone"}}}


def _detail(number):
    return client.get(f"/api/issues/{OWNER}/{REPO}/{number}", headers=_headers)


def _events(number):
    return client.get(f"/api/issues/{OWNER}/{REPO}/{number}/events", headers=_headers)


def _assert_valid_json(resp):
    body = json.loads(resp.text)  # stdout 契约：响应体恒为合法 JSON
    assert isinstance(body, dict)
    return body


class TestVcsOnlyIssueWithoutCard:
    def test_detail_marks_not_requirement_card(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_vcs_issue_lookup",
                            lambda owner, repo, number, user: _hosted_issue(number))
        r = _detail(775)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["code"] == "not_requirement_card"
        assert d["requirement_card"]["exists"] is False
        assert d["requirement_card"]["source"] == "vcs"
        assert d["source"] == "vcs"
        assert d["issue_id"] is None
        # 不再「字段全 null」：VCS 原文仍可读。
        assert d["title"] == "外部托管仓存量需求"

    def test_events_empty_stream_is_structured_json(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_vcs_issue_lookup",
                            lambda owner, repo, number, user: _hosted_issue(number))
        r = _events(775)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["events"] == [] and d["segments"] == []
        assert d["total"] == 0
        assert d["events_count"] == 0
        assert d["source"] == "vcs"
        assert d["code"] == "not_requirement_card"

    def test_events_no_card_does_not_backfill_internal_row(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_vcs_issue_lookup",
                            lambda owner, repo, number, user: _hosted_issue(number))
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
            lambda rk, number: (_ for _ in ()).throw(
                AssertionError("events 只读端点不得回填内部行")))
        r = _events(776)
        assert r.status_code == 200, r.text
        with db_lock:
            row = db.cursor().execute(
                "SELECT COUNT(*) FROM issue WHERE repo_key=? AND issue_number=?",
                (REPO_KEY, "776")).fetchone()
        assert int(row[0] or 0) == 0


class TestLedgerEventsWithoutCard:
    def test_detail_marks_not_requirement_card(self):
        _insert_event(780, title="事件标题")
        r = _detail(780)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["code"] == "not_requirement_card"
        assert d["requirement_card"]["exists"] is False
        assert d["requirement_card"]["source"] == "ledger"
        assert d["issue_id"] is None
        # 事件仍可读，字段不全空。
        assert d["events_count"] == 1
        assert d["title"] == "事件标题"

    def test_events_nonempty_marks_not_requirement_card(self):
        _insert_event(781, title="事件标题")
        r = _events(781)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["code"] == "not_requirement_card"
        assert d["requirement_card"]["exists"] is False
        assert d["requirement_card"]["source"] == "ledger"
        assert d["total"] == 1
        assert d["events"][0]["title"] == "事件标题"

    def test_events_empty_ledger_without_card_marks_not_requirement_card(self):
        _insert_issue_state(782)
        r = _events(782)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["events"] == [] and d["total"] == 0
        assert d["source"] == "ledger"
        assert d["code"] == "not_requirement_card"
        assert d["requirement_card"]["exists"] is False
        assert d["requirement_card"]["source"] == "ledger"


class TestNotFoundAndFailureDistinguishable:
    def test_missing_issue_404_issue_not_found(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_vcs_issue_lookup", lambda *a, **k: None)
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
            lambda rk, number: ("missing", {}))
        det, ev = _detail(999), _events(999)
        assert det.status_code == 404 and ev.status_code == 404
        assert _assert_valid_json(det)["detail"]["error_code"] == "issue_not_found"
        assert _assert_valid_json(ev)["detail"]["error_code"] == "issue_not_found"

    def test_unverifiable_vcs_404_internal_sync_missing(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(issues_mod, "_vcs_issue_lookup", lambda *a, **k: None)
        monkeypatch.setattr(
            "src.domains.runtime.pipeline.event_pipeline.fetch_issue_via_vcs",
            lambda rk, number: ("unknown", {}))
        det, ev = _detail(998), _events(998)
        assert det.status_code == 404 and ev.status_code == 404
        assert _assert_valid_json(det)["detail"]["error_code"] == "internal_sync_missing"
        assert _assert_valid_json(ev)["detail"]["error_code"] == "internal_sync_missing"


class TestNoRegression:
    def test_registered_card_without_events_stays_empty_stream(self):
        _insert_card(900, title="已登记卡片")
        r = _events(900)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["events"] == [] and d["segments"] == []
        assert d["total"] == 0
        assert d["events_count"] == 0
        assert d["source"] == "ledger"
        assert "code" not in d

    def test_registered_card_with_events_normal_path(self):
        _insert_card(901, title="正常卡片")
        _insert_event(901)
        det, ev = _detail(901), _events(901)
        assert det.status_code == 200 and ev.status_code == 200
        d, e = _assert_valid_json(det), _assert_valid_json(ev)
        assert d.get("code") is None and e.get("code") is None
        assert d["issue_id"] is not None
        assert e["total"] == 1 and len(e["segments"]) == 1
        assert "events_count" not in e

    def test_events_read_error_remains_valid_json(self, monkeypatch):
        import src.domains.runtime.routes.issues as issues_mod
        monkeypatch.setattr(
            issues_mod, "_group_events_by_issue",
            lambda repo_keys, numbers=None: issues_mod.IssueEventGroups({}, read_failed=True))
        r = _events(902)
        assert r.status_code == 200, r.text
        d = _assert_valid_json(r)
        assert d["read_error"] is True
        assert d["events"] == []
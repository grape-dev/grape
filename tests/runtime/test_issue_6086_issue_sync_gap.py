"""Issue #6086：平台台账有、VCS 侧缺号（同步缺口）的识别与降级路径。

覆盖：
- ``issue_sync_gap.resolve_issue_sync`` 三态裁决 + 核验结果回写台账；
- ``issues detail`` 对未核验卡片现场核验并输出 ``vcs_check=missing``；
- ``git-repo issues get`` 上游 404 + 平台台账存在 → ``error_code=VCS_ISSUE_MISSING``；
- ``git-repo issues comments create`` 404 → 可机读错误，或显式降级为平台事件流；
- 平台台账也没有时，404 保持原样（不与同步缺口混淆）。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault(
    "DEVOPS_DB_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api.main import app
from src.api.deps import get_current_user_or_api_key
from src.kernel.session_manager import db, db_lock
from src.domains.runtime import public as runtime_public
from src.domains.runtime.pipeline import event_pipeline
import src.domains.runtime.vcs.issue_sync_gap as gap
import src.api.git_repo_api as git_repo_api
import src.domains.runtime.routes.issues as issues_routes

OWNER = "test6086"
REPO = "syncgap"
REPO_KEY = f"gitcode:{OWNER}/{REPO}"
UID = 6086001

client = TestClient(app)


def _clean():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM issue WHERE repo_key=?", (REPO_KEY,))
        c.execute("DELETE FROM events WHERE repo_key=?", (REPO_KEY,))
        db.commit()


def _mk(number=468, title="Issue #468 sync gap"):
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO issue (user_id, assignee, repo_key, issue_number, title, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(UID), "grape_bot", REPO_KEY, number, title, "processing"))
        db.commit()


def _override_user():
    app.dependency_overrides[get_current_user_or_api_key] = lambda: {
        "id": UID, "username": "sync_tester", "auth_type": "jwt",
        "user_id": UID, "repo_key": REPO_KEY}


def _clear_override():
    app.dependency_overrides.pop(get_current_user_or_api_key, None)


_DB_READY = False


def setup_function(_fn):
    global _DB_READY
    if not _DB_READY:
        try:
            from src.api import db_setup
            db_setup.init_database()
        except Exception:
            pass
        _DB_READY = True
    _clean()
    _override_user()
    assert callable(getattr(event_pipeline, "fetch_issue_via_vcs", None))


def teardown_function(_fn):
    _clean()
    _clear_override()


def test_resolve_vcs_missing_probes_and_persists(monkeypatch):
    _mk(468)
    monkeypatch.setattr(event_pipeline, "fetch_issue_via_vcs",
                        lambda rk, n: ("missing", {}))

    res = gap.resolve_issue_sync([REPO_KEY], "468")
    assert res["status"] == gap.STATUS_VCS_MISSING
    assert res["vcs_check"] == "missing"
    assert res["vcs_exists"] is False
    assert res["probed"] is True

    row = runtime_public.issue_brief(REPO_KEY, 468)
    assert row["vcs_exists"] is False
    assert row["vcs_checked_at"]


def test_resolve_vcs_exists_probes_and_persists(monkeypatch):
    _mk(469, title="live issue")
    monkeypatch.setattr(event_pipeline, "fetch_issue_via_vcs",
                        lambda rk, n: ("exists", {"title": "live issue"}))

    res = gap.resolve_issue_sync([REPO_KEY], "469")
    assert res["status"] == gap.STATUS_EXISTS
    assert res["vcs_check"] == "ok"
    assert res["vcs_exists"] is True

    row = runtime_public.issue_brief(REPO_KEY, 469)
    assert row["vcs_exists"] is True
    assert row["vcs_checked_at"]


def test_resolve_platform_missing_does_not_probe(monkeypatch):
    called = []
    monkeypatch.setattr(event_pipeline, "fetch_issue_via_vcs",
                        lambda rk, n: called.append((rk, n)) or ("missing", {}))

    res = gap.resolve_issue_sync([REPO_KEY], "999")
    assert res["status"] == gap.STATUS_PLATFORM_MISSING
    assert res["probed"] is False
    assert called == []


def test_issue_detail_reports_vcs_missing(monkeypatch):
    _mk(468)
    monkeypatch.setattr(event_pipeline, "fetch_issue_via_vcs",
                        lambda rk, n: ("missing", {}))
    # detail 的 state/labels 读回不参与本用例（避免真实上游出网）。
    monkeypatch.setattr(issues_routes, "_vcs_issue_lookup", lambda *a, **k: None)

    r = client.get(f"/api/issues/{OWNER}/{REPO}/468")
    assert r.status_code == 200
    body = r.json()
    assert body["vcs_check"] == "missing"
    assert body["vcs_check_reason"] == "vcs_issue_missing"
    assert body["vcs_exists"] is False
    assert body["degraded_read_path"]["endpoint"] == f"/api/issues/{OWNER}/{REPO}/468"


def test_git_repo_issues_get_404_marks_vcs_issue_missing(monkeypatch):
    _mk(468)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")

    def _raise_404(*a, **k):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Issue Not Found"})

    monkeypatch.setattr(git_repo_api, "_vcs_req", _raise_404)

    r = client.get(f"/api/git-repo/{OWNER}/{REPO}/issues/468")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["error_code"] == gap.ERROR_CODE_VCS_ISSUE_MISSING
    assert detail["reason"] == "vcs_issue_missing"
    assert detail["vcs_check"] == "missing"
    assert detail["vcs_missing"] is True
    assert detail["platform_issue"]["issue_number"] == 468


def test_git_repo_issues_get_plain_404_without_platform_row(monkeypatch):
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")

    def _raise_404(*a, **k):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Issue Not Found"})

    monkeypatch.setattr(git_repo_api, "_vcs_req", _raise_404)

    r = client.get(f"/api/git-repo/{OWNER}/{REPO}/issues/999")
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert "error_code" not in detail or detail["error_code"] != gap.ERROR_CODE_VCS_ISSUE_MISSING


def test_git_repo_comment_404_marks_vcs_issue_missing(monkeypatch):
    _mk(468)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(git_repo_api, "_release_guard_reject", lambda *a, **k: None)

    def _raise_404(*a, **k):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Issue Not Found"})

    monkeypatch.setattr(git_repo_api, "_vcs_req", _raise_404)

    r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/468/comments",
                    json={"body": "hello"})
    assert r.status_code == 404
    detail = r.json()["detail"]
    assert detail["error_code"] == gap.ERROR_CODE_VCS_ISSUE_MISSING
    assert detail["vcs_missing"] is True


def test_git_repo_comment_platform_fallback_writes_event(monkeypatch):
    _mk(468)
    monkeypatch.setattr(git_repo_api, "_repo_token", lambda *a, **k: "tok")
    monkeypatch.setattr(git_repo_api, "_capability_guard", lambda *a, **k: None)
    monkeypatch.setattr(git_repo_api, "_release_guard_reject", lambda *a, **k: None)

    def _raise_404(*a, **k):
        raise HTTPException(status_code=404, detail={"code": 404, "message": "Issue Not Found"})

    monkeypatch.setattr(git_repo_api, "_vcs_req", _raise_404)

    r = client.post(f"/api/git-repo/{OWNER}/{REPO}/issues/468/comments",
                    json={"body": "hello on platform", "allow_platform_fallback": True})
    assert r.status_code == 200
    body = r.json()
    assert body["degraded"] is True
    assert body["storage"] == "platform_event"
    assert body["vcs_missing"] is True
    seq = body["platform_event_seq"]
    assert seq > 0

    with db_lock:
        c = db.cursor()
        c.execute("SELECT event_type, issue_id, summary, source FROM events WHERE seq=?",
                  (seq,))
        row = c.fetchone()
    assert row is not None
    assert row[0] == "issue_comment"
    assert row[1] == "#468"
    assert "hello on platform" in (row[2] or "")
    assert row[3] == "platform_fallback"
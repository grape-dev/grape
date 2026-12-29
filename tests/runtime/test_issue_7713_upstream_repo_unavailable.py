"""Issue #7713：上游仓库不可用（403 Project not found / VCS_ISSUE_MISSING）回归。"""
from __future__ import annotations

import base64
import json
import os
import sys
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.kernel import upstream_repo as ur
from src.kernel.repo_archive import REASON_PROJECT_NOT_FOUND as ARCHIVE_PNF
from src.domains.runtime.agents import failure_info as fi
from src.domains.runtime.engine import service
from src.kernel.session_manager import db, db_lock

PROJECT_NOT_FOUND_403 = "HTTP 403 Project not found (request-id rid-7713)"
VCS_MISSING_TEXT = "VCS_ISSUE_MISSING: platform issue exists but missing in vcs"


def test_classify_project_not_found_403_and_vcs_issue_missing():
    assert ur.classify(403, "Project not found") == ur.REASON_PROJECT_NOT_FOUND
    assert ur.classify(403, "permission denied") == ur.REASON_PERMISSION_REVOKED
    assert ur.classify(404, "Project not found") == ""
    assert ur.classify(404, "Issue Not Found", "VCS_ISSUE_MISSING") == ur.REASON_VCS_ISSUE_MISSING
    assert ur.is_upstream_repo_unavailable(PROJECT_NOT_FOUND_403)
    assert ur.is_upstream_repo_unavailable(VCS_MISSING_TEXT)
    assert not ur.is_upstream_repo_unavailable("git-repo pulls get -> HTTP 404 Project not found")
    assert not ur.is_upstream_repo_unavailable("Forbidden by policy")


def test_build_error_payload_structured_diagnostic():
    payload = ur.build_error_payload(
        status_code=403, text=PROJECT_NOT_FOUND_403, repo_key="gitcode:o/r",
        layer=ur.FAILURE_LAYER_GIT_REPO_API)
    assert payload["error_code"] == "upstream_repo_unavailable"
    assert payload["error_type"] == "UpstreamRepoUnavailableError"
    assert payload["repo_key"] == "gitcode:o/r"
    assert payload["http_status"] == 403
    assert payload["vcs_error_code"] == "PROJECT_NOT_FOUND"
    assert payload["ledger_vcs_mismatch"] is False
    assert payload["retryable"] is False
    assert payload["patch_delivery"]["channel"] == "patch"
    assert payload["diagnostic"]["error_code"] == "upstream_repo_unavailable"

    gap = ur.build_error_payload(
        status_code=404, text=VCS_MISSING_TEXT, repo_key="gitcode:o/r",
        reason=ur.REASON_VCS_ISSUE_MISSING, vcs_error_code="VCS_ISSUE_MISSING",
        platform_issue_exists=True)
    assert gap["vcs_error_code"] == "VCS_ISSUE_MISSING"
    assert gap["ledger_vcs_mismatch"] is True
    assert gap["diagnostic"]["ledger_vcs_mismatch"] is True


def test_precheck_blocks_when_probe_unavailable_and_fails_open_when_unknown():
    block = ur.precheck_dispatch_repo(
        "gitcode:o/r", "coding",
        probe=lambda rk: {"reachable": False, "reason": ur.REASON_PROJECT_NOT_FOUND,
                          "http_status": 403,
                          "vcs_error_code": ur.VCS_ERROR_CODE_PROJECT_NOT_FOUND,
                          "detail": "403 Project not found"})
    assert block["error_code"] == "upstream_repo_unavailable"
    assert block["diagnostic"]["repo_key"] == "gitcode:o/r"
    assert block["diagnostic"]["http_status"] == 403
    assert block["retryable"] is False
    assert ur.precheck_dispatch_repo(
        "gitcode:o/r", "coding",
        probe=lambda rk: {"reachable": None, "reason": "", "http_status": 0}) is None
    assert ur.precheck_dispatch_repo("gitcode:o/r", "coding") is None


def test_precheck_blocks_dependency_check_with_reason_code(monkeypatch):
    from src.domains.runtime.engine.dependency_check import (
        DependencyError, validate_task_dependencies,
    )

    monkeypatch.setattr(
        "src.domains.runtime.vcs.upstream_repo_runtime.precheck_dispatch_repo",
        lambda *a, **k: {
            "_error": "[upstream_repo_unavailable] 上游仓库不可用",
            "error_code": "upstream_repo_unavailable",
        })
    task = {"id": "t7713", "repo_key": "gitcode:o/r", "agent_type": "coding",
            "prompt": "do it", "skill": "coding"}
    with pytest.raises(DependencyError) as ei:
        validate_task_dependencies(task)
    assert "upstream_repo_unavailable" in str(ei.value)


def test_git_repo_vcs_req_maps_403_project_not_found(monkeypatch):
    import src.api.git_repo_api as gra
    from src.domains.mgmt.user.repo_manager import UpstreamAPIError

    class _Mod:
        @staticmethod
        def request(method, url, token, body):
            raise UpstreamAPIError(method, url, 403, "Project not found")

    monkeypatch.setattr(gra, "_provider_module", lambda p: _Mod)
    monkeypatch.setattr(gra, "_log_upstream_failure", lambda *a, **k: None)
    with pytest.raises(HTTPException) as ei:
        gra._vcs_req("gitcode", "POST",
                     "https://gitcode.com/api/v5/repos/o/r/issues",
                     "tk_test_7713", {"body": "x"})
    detail = ei.value.detail
    assert ei.value.status_code == 403
    assert detail["error_code"] == "upstream_repo_unavailable"
    assert detail["repo_key"]
    assert detail["http_status"] == 403
    assert detail["vcs_error_code"] == "PROJECT_NOT_FOUND"
    assert "patch_delivery" in detail


def test_git_proxy_403_project_not_found_returns_structured_error(monkeypatch):
    import src.api.git_proxy as gp

    app = FastAPI()
    app.include_router(gp.router)
    client = TestClient(app)
    user = {"id": "u-7713", "username": "", "auth_type": "takeover",
            "session_kind": "takeover", "session_key": "takeover:t-7713",
            "repo_key": "gitcode:example-user/demo", "agent_type": "coding"}
    monkeypatch.setattr(gp, "_user_from_token", lambda token: dict(user))
    monkeypatch.setattr(gp, "_repo_token", lambda *a, **k: "BOT_PAT")
    monkeypatch.setattr(gp, "clone_url",
                        lambda repo_key: "https://up.example/example-user/demo.git")
    monkeypatch.setattr(gp, "clone_auth_header", lambda *a: "Basic BOT")
    monkeypatch.setattr(gp, "_UPSTREAM_TRANSPORT", httpx.MockTransport(
        lambda request: httpx.Response(
            403, content=b"Project not found (request-id rid-403)")))
    raw = base64.b64encode(b"tko:tko_7713").decode()
    r = client.get(
        "/api/git-proxy/example-user/demo.git/info/refs?service=git-upload-pack",
        headers={"Authorization": "Basic " + raw})
    assert r.status_code == 403
    assert r.headers["x-grape-error-code"] == "upstream_repo_unavailable"
    body = r.json()
    assert body["error_code"] == "upstream_repo_unavailable"
    assert body["http_status"] == 403
    assert body["vcs_error_code"] == "PROJECT_NOT_FOUND"
    assert body["diagnostic"]["repo_key"] == "gitcode:example-user/demo"
    assert body["patch_delivery"]["channel"] == "patch"


def test_failure_info_and_fail_task_normalize_both_error_paths():
    info = fi.failure_info_for_exit([PROJECT_NOT_FOUND_403],
                                    PROJECT_NOT_FOUND_403, -1)
    assert info["error_type"] == "UpstreamRepoUnavailableError"
    assert info["error_code"] == "upstream_repo_unavailable"
    assert info["failure_category"] == "upstream_repo_unavailable"
    assert info["upstream_repo_unavailable"] is True
    assert info["retryable"] is False
    assert info["patch_delivery"]["channel"] == "patch"

    gap_info = fi.failure_info_for_exit(
        [{"error_code": "upstream_repo_unavailable", "message": "issue missing",
          "reason": "vcs_issue_missing", "http_status": 404,
          "vcs_error_code": "VCS_ISSUE_MISSING", "ledger_vcs_mismatch": True,
          "repo_key": "gitcode:o/r"}], "issue missing", -1)
    assert gap_info["error_code"] == "upstream_repo_unavailable"
    assert gap_info["vcs_error_code"] == "VCS_ISSUE_MISSING"
    assert gap_info["ledger_vcs_mismatch"] is True
    assert gap_info["http_status"] == 404

    repo = "gitcode:issue7713/e2e"
    seq = 771301
    task_id = "t_7713_e2e"
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo,))
        c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
        ts = datetime.now(timezone.utc).isoformat()
        c.execute("INSERT INTO events (seq, repo_key, event_type, status, issue_id) "
                  "VALUES (?, ?, ?, ?, ?)",
                  (seq, repo, "a2a_event", "running", "#7713"))
        c.execute("INSERT INTO agent_tasks (id, agent_session_id, runtime_id, event_seq, "
                  "issue_id, repo_key, agent_type, prompt, status, created_at) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (task_id, "sess-7713-e2e", 7, seq, "#7713", repo, "coding",
                   "p", "running", ts))
        db.commit()
    try:
        service.fail_task(task_id, PROJECT_NOT_FOUND_403, exit_code=-1)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT failure_info FROM events WHERE seq=?", (seq,))
            ev = c.fetchone()
            c.execute("SELECT errors, status, result_text FROM agent_tasks WHERE id=?",
                      (task_id,))
            task = c.fetchone()
        info = json.loads(ev[0]) if ev and ev[0] else {}
        errs = json.loads(task[0]) if task and task[0] else []
        assert info["error_code"] == "upstream_repo_unavailable"
        assert info["http_status"] == 403
        assert info["vcs_error_code"] == "PROJECT_NOT_FOUND"
        assert info["patch_delivery"]["channel"] == "patch"
        assert task[1] in ("failed", "blocked")
        assert "upstream_repo_unavailable" in (task[2] or "")
        assert any(isinstance(e, dict)
                   and e.get("error_code") == "upstream_repo_unavailable"
                   for e in errs), errs
    finally:
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM agent_tasks WHERE repo_key=?", (repo,))
            c.execute("DELETE FROM events WHERE repo_key=?", (repo,))
            db.commit()


def test_repo_archive_404_path_still_wins_over_upstream_classifier():
    from src.kernel import repo_archive as ra
    assert ra.classify(404, "Project not found") == ARCHIVE_PNF
    info = fi.failure_info_for_exit(
        ["git-repo pulls get -> HTTP 404 Project not found (request-id 772b)"],
        "git-repo pulls get -> HTTP 404 Project not found", -1)
    assert info["error_code"] == "repo_archived"

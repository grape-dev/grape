from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_6282_a2a.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from unittest.mock import patch

from src.api.db_setup import init_database
from src.domains.runtime.routes.webhook import (
    _a2a_guard_skip_response,
    _a2a_qa_verdict_skip_response,
    _a2a_skip_response,
)

init_database()

REPO_KEY = "gitcode:owner/repo"
ISSUE = "5"
HEAD = "708c1760aa11bb22cc33dd44ee55ff6677889900"


def _body(resp) -> dict:
    return json.loads(resp.body)


def _guard(kind: str, info: dict):
    with patch("src.api.a2a_dispatch_guard.record_skip"), \
            patch("src.api.a2a_dispatch_guard.detect_dispatch_storm"):
        return _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "scene-1", kind, info)


def _qa(gate: dict):
    with patch("src.api.a2a_dispatch_guard.record_skip"), \
            patch("src.api.a2a_dispatch_guard.detect_dispatch_storm"):
        return _a2a_qa_verdict_skip_response(
            REPO_KEY, ISSUE, "coding", gate, "564")


def test_duplicate_key_is_distinguishable_success():
    resp = _guard("duplicate_key",
                  {"seq": 9, "status": "completed",
                   "created_at": "2026-01-01 00:00:00"})
    data = _body(resp)
    assert resp.status_code == 200, data
    assert data["ok"] is True, data
    assert data["duplicated"] is True, data
    assert data["handoff_result"] == "ok", data
    assert data["seq"] == 9, data
    assert data["existing_seq"] == 9, data
    assert data["retryable"] is False, data
    assert "skipped" not in data, data


def test_qa_verdict_duplicate_is_distinguishable_success():
    data = _body(_qa({
        "action": "dedupe", "verdict_seq": 5, "verdict": "fail",
        "verdict_head_sha": HEAD, "existing_seq": 3,
    }))
    assert data["ok"] is False, data
    assert data["skipped"] == "qa_verdict_duplicate", data
    assert data["duplicated"] is True, data
    assert data["existing_seq"] == 3, data
    assert data["retryable"] is False, data


def test_qa_verdict_head_aligned_is_distinguishable_success():
    data = _body(_qa({
        "action": "aligned", "verdict_seq": 6, "verdict": "pass",
        "verdict_head_sha": HEAD, "live_head_sha": HEAD,
    }))
    assert data["ok"] is False, data
    assert data["skipped"] == "qa_verdict_head_aligned", data
    assert data["duplicated"] is True, data
    assert data["existing_seq"] == 0, data
    assert data["retryable"] is False, data


def test_real_failure_stays_non_success():
    data = _body(_a2a_skip_response(
        "repo_mismatch", agent="coding",
        detail={"issue_number": 6282, "expected_repository": "other/repo",
                "actual_repository": "owner/repo"}))
    assert data["ok"] is False, data
    assert data.get("duplicated") is not True, data
    assert data["handoff_result"] == "rejected", data


def test_occupancy_gates_stay_non_success():
    for kind, info in (
        ("downstream_running", {"seq": 7, "agent": "qa", "status": "running"}),
        ("cross_channel_active", {"seq": 8, "agent": "qa", "status": "running"}),
    ):
        data = _body(_guard(kind, info))
        assert data["ok"] is False, (kind, data)
        assert data.get("duplicated") is not True, (kind, data)

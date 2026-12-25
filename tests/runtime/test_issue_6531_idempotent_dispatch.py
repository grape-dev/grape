from __future__ import annotations

import json
import os
from unittest.mock import patch

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

import pytest

from src.domains.runtime.routes.webhook import (
    _A2A_IDEMPOTENT_DISPATCH_KINDS,
    _a2a_dispatch_state,
    _a2a_guard_skip_response,
)

REPO_KEY = "gitcode:owner/repo"
ISSUE = "5"


def _guard(kind, info):
    with patch("src.api.a2a_dispatch_guard.record_skip"), \
            patch("src.api.a2a_dispatch_guard.detect_dispatch_storm"):
        resp = _a2a_guard_skip_response(
            REPO_KEY, ISSUE, "coding", "default", kind, dict(info))
    return resp, json.loads(resp.body)


@pytest.mark.parametrize("kind,status", [
    ("duplicate_key", "completed"),
    ("active_dispatch", "running"),
    ("duplicate_fingerprint", "running"),
])
def test_dedup_hit_is_idempotent_success(kind, status):
    seq = 205955
    resp, data = _guard(kind, {"seq": seq, "status": status})
    assert kind in _A2A_IDEMPOTENT_DISPATCH_KINDS
    assert resp.status_code == 200, data
    assert data["ok"] is True
    assert data["handoff_result"] == "ok"
    assert data["already_dispatched"] is True
    assert data["idempotent"] is True
    assert data["reason_code"] == "already_dispatched"
    assert data["retryable"] is False
    assert data["queue"] is False
    assert data["existing_seq"] == seq
    assert data["existing_status"] == status
    assert data["dedup_kind"] == kind
    assert data["seq"] == seq
    assert data.get("event"), data
    assert data["event"]["seq"] == seq
    assert data["event"]["status"] == status
    assert "skipped" not in data
    assert data.get("duplicated") is True


def test_cross_channel_active_stays_a_hard_conflict():
    resp, data = _guard("cross_channel_active", {"seq": 12, "status": "running"})
    assert resp.status_code == 409, data
    assert data["skipped"] == "cross_channel_active"
    assert data["error_code"] == "A2A_GATE_CROSS_CHANNEL_ACTIVE"
    assert "already_dispatched" not in data


def test_downstream_running_is_still_not_dispatched():
    resp, data = _guard(
        "downstream_running", {"seq": 7, "agent": "qa", "status": "running"})
    assert resp.status_code == 200
    assert data["skipped"] == "downstream_running"
    assert data["ok"] is False
    assert data["retryable"] is True
    assert data["queue"] is True
    assert "already_dispatched" not in data


@pytest.mark.parametrize("found,status,expected", [
    (False, "", "absent"),
    (True, "queued", "pending"),
    (True, "running", "running"),
    (True, "dispatched", "running"),
    (True, "completed", "completed"),
    (True, "failed", "failed"),
    (True, "cancelled", "failed"),
    (True, "busy", "unknown"),
    (True, "skipped", "unknown"),
])
def test_dispatch_state_mapping(found, status, expected):
    assert _a2a_dispatch_state(found, status) == expected

def test_idempotent_hit_without_seq_emits_existing_seq_zero():
    resp, data = _guard("duplicate_key", {"seq": 0, "status": "",
                                          "created_at": "2026-01-01 00:00:00"})
    assert data["ok"] is True, data
    assert data["duplicated"] is True, data
    assert data["seq"] == 0, data
    assert "existing_seq" in data and data["existing_seq"] == 0, data
    assert "skipped" not in data, data

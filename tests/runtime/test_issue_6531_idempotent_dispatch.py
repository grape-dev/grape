"""Issue #6531：派发已登记/进行中 → 幂等成功态（已派发、勿重试）。

覆盖验收：
- duplicate_key / active_dispatch / duplicate_fingerprint
  命中时返回 200 + handoff_result=ok + already_dispatched=true + retryable=false，
  并回带原事件 existing_seq/existing_status；
- cross_channel_active 保持 409 冲突语义（另一触发通道持有守卫）。
- 真实「目标未派发」的 downstream_running 仍保持失败型可排队跳过；
- GET /api/a2a/status 将事件状态归一为 dispatch_state（absent/pending/running/
  completed/failed/unknown），供 Agent 直接判定是否已派发。
"""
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
    assert data["event"]["seq"] == seq
    assert data["event"]["status"] == status
    # 旧的失败型跳过码不再出现，Agent 不会把它当失败重试。
    assert "skipped" not in data


def test_cross_channel_active_stays_a_hard_conflict():
    # 跨通道守卫持有者来自另一通道，本 handoff 未被派发；静默当成功会丢交办，
    # 保留 #5119 的 409 + queue 语义，不纳入幂等成功。
    resp, data = _guard("cross_channel_active", {"seq": 12, "status": "running"})
    assert resp.status_code == 409, data
    assert data["skipped"] == "cross_channel_active"
    assert data["error_code"] == "A2A_GATE_CROSS_CHANNEL_ACTIVE"
    assert "already_dispatched" not in data


def test_downstream_running_is_still_not_dispatched():
    resp, data = _guard(
        "downstream_running", {"seq": 7, "agent": "qa", "status": "running"})
    # 目标 handoff 尚未派发（被下游挡住），仍按可排队跳过，不能伪装成已派发。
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
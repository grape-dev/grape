"""Issue #6282 + 88/90 轮定论：A2A 幂等语义两族。

幂等成功族（ok=true + duplicated=true + existing_seq 回显 + 无 skipped）：
duplicate_key / duplicate_fingerprint / active_dispatch（#6531 契约）。
拒绝语义族（ok=false + skipped + conflict_reason，retryable=False——90 轮
CS8-05：永久命中不得重试）：qa_verdict_duplicate / qa_verdict_head_aligned
（消费方 #6406/#5270/#6909），信封增量带 duplicated / existing_seq 键供机器
区分。占用类门禁（downstream_running / cross_channel_active）与真实失败
保持 ok=false。
"""
from __future__ import annotations

import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ["DEVOPS_DB_PATH"] = os.path.join(ROOT, "data", "test_issue_6282_a2a.db")
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_USER", "DEVOPS_DB_PASSWORD",
           "DEVOPS_DB_NAME", "DEVOPS_DB_PORT"):
    os.environ.pop(_k, None)

from unittest.mock import patch  # noqa: E402

from src.api.db_setup import init_database  # noqa: E402
from src.domains.runtime.routes.webhook import (  # noqa: E402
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
    # 幂等重复 = 成功（CLI 按 ok 判定 → rc=0）
    assert data["ok"] is True, data
    assert data["duplicated"] is True, data
    assert data["handoff_result"] == "ok", data
    # 仍可机械区分是「重复」而非「新建」
    # A14 对齐（#60306279 复审）：顶层 seq=原事件 seq（既有契约），幂等成功
    # 不输出 skipped（schema：skipped 恒 ok=false）；区分走 duplicated/existing_seq。
    assert data["seq"] == 9, data
    assert data["existing_seq"] == 9, data
    assert data["retryable"] is False, data
    assert "skipped" not in data, data


def test_qa_verdict_duplicate_is_distinguishable_success():
    data = _body(_qa({
        "action": "dedupe", "verdict_seq": 5, "verdict": "fail",
        "verdict_head_sha": HEAD, "existing_seq": 3,
    }))
    # A14（88 轮 F-1）：qa_verdict 族保持既有拒绝语义（#6406/#5270/#6909
    # 消费方按 skipped/conflict_reason 归类）；幂等区分走增量键 duplicated +
    # existing_seq（不翻 ok、不删 skipped）。
    assert data["ok"] is False, data
    assert data["skipped"] == "qa_verdict_duplicate", data
    assert data["duplicated"] is True, data
    assert data["existing_seq"] == 3, data
    assert data["retryable"] is False, data  # 永久命中不得可重试（90 轮 CS8-05）


def test_qa_verdict_head_aligned_is_distinguishable_success():
    data = _body(_qa({
        "action": "aligned", "verdict_seq": 6, "verdict": "pass",
        "verdict_head_sha": HEAD, "live_head_sha": HEAD,
    }))
    # A14（92 轮证据 1）：head_aligned 保持拒绝语义；existing_seq 保持 base
    # 既有语义（无显式值=0——那是「原已派发事件」的键，不是 verdict 事件）；
    # 幂等区分由 duplicated=true 承担。
    assert data["ok"] is False, data
    assert data["skipped"] == "qa_verdict_head_aligned", data
    assert data["duplicated"] is True, data
    assert data["existing_seq"] == 0, data
    assert data["retryable"] is False, data  # 永久命中不得可重试（90 轮 CS8-05）


def test_real_failure_stays_non_success():
    data = _body(_a2a_skip_response(
        "repo_mismatch", agent="coding",
        detail={"issue_number": 6282, "expected_repository": "other/repo",
                "actual_repository": "owner/repo"}))
    assert data["ok"] is False, data
    assert data.get("duplicated") is not True, data
    assert data["handoff_result"] == "rejected", data


def test_occupancy_gates_stay_non_success():
    """占用类门禁（downstream_running / cross_channel_active）保持拒绝——
    名实对齐（90 轮 CS8-05）：本用例不覆盖 active_dispatch（其归幂等成功族，
    由 #6531 套件断言 ok=true）。"""
    for kind, info in (
        ("downstream_running", {"seq": 7, "agent": "qa", "status": "running"}),
        ("cross_channel_active", {"seq": 8, "agent": "qa", "status": "running"}),
    ):
        data = _body(_guard(kind, info))
        assert data["ok"] is False, (kind, data)
        assert data.get("duplicated") is not True, (kind, data)
    # #6531 契约：active_dispatch（同上下文活跃事件）保持幂等成功语义
    # （already_dispatched + 勿重试）；#6282 的 duplicated 键仅约束
    # duplicate_key/qa_verdict 族（真去重命中），不覆盖活跃持有者。

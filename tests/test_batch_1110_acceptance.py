"""批级验收：2026-11-10 未回退特性（#1660 / #1691）行为契约验证。

设计原则：mock 数据驱动**真实入口函数**，不复制判定逻辑。
- #1660 REPO_OWNER/REPO_NAME 由 REPO_FULL_NAME 派生（src/repo_key.derive_repo_identity、
  src/api/chat_session_env.chat_repo_env、src/api/event_pipeline.build_task_env）
- #1691 a2a handoff 成功响应补 event（src/api/routes/webhook._augment_a2a_dispatch_response）

本文件是验收证据，不进版本库。
"""
from __future__ import annotations

import inspect
import logging

import pytest

from src.repo_key import derive_repo_identity, from_repo_key
from src.api.chat_session_env import chat_repo_env


# ══════════════════════════════════════════════════════════════
# #1660 场景一：REPO_FULL_NAME 与触发人不一致（反馈 2874 现场）
# 期望：owner/name 来自 REPO_FULL_NAME，绝不落成触发人账号
# ══════════════════════════════════════════════════════════════
def test_1660_owner_comes_from_full_name_not_trigger_account():
    full, owner, name = derive_repo_identity(
        "acme-org/demo-portal", "gitcode:acme-org/demo-portal")
    assert (full, owner, name) == ("acme-org/demo-portal", "acme-org", "demo-portal")
    # 触发人账号（alice）与 owner 不同，绝不能出现在 owner 位
    assert owner != "alice"


def test_1660_provider_prefixed_full_name_is_stripped():
    full, owner, name = derive_repo_identity(
        "gitcode:mm6667/blog", "gitcode:mm6667/blog")
    assert (full, owner, name) == ("mm6667/blog", "mm6667", "blog")
    assert ":" not in full


# ══════════════════════════════════════════════════════════════
# #1660 场景二：REPO_FULL_NAME 缺失 → 回退 repo_key 并告警（不得静默）
# ══════════════════════════════════════════════════════════════
def test_1660_missing_full_name_falls_back_to_repo_key_with_warning(caplog):
    with caplog.at_level(logging.WARNING):
        full, owner, name = derive_repo_identity("", "gitcode:owner/repo")
    assert (full, owner, name) == ("owner/repo", "owner", "repo")
    assert any("fallback to repo_key" in r.getMessage() for r in caplog.records), \
        "回退必须留 warning，不能静默"


def test_1660_derivation_failure_is_empty_not_owner(caplog):
    """双源都不可拆 → 返回空三元组（调用方决定不注入），且不猜成仓库属主。"""
    with caplog.at_level(logging.WARNING):
        full, owner, name = derive_repo_identity("bare", "")
    assert (full, owner, name) == ("", "", "")
    assert any("cannot derive" in r.getMessage() for r in caplog.records)


def test_1660_pseudo_chat_repo_yields_nothing():
    """伪仓库（chat:xxx）不注入仓库身份变量。"""
    assert chat_repo_env("chat:1234-abc") == {}
    assert chat_repo_env("") == {}


# ══════════════════════════════════════════════════════════════
# #1660 场景三：chat / IM 路径注入（原来完全没注入仓库身份）
# ══════════════════════════════════════════════════════════════
def test_1660_chat_repo_env_injects_three_vars():
    env = chat_repo_env("gitcode:acme-org/demo-portal")
    assert env == {
        "REPO_FULL_NAME": "acme-org/demo-portal",
        "REPO_OWNER": "acme-org",
        "REPO_NAME": "demo-portal",
    }


def test_1660_build_task_env_uses_same_derivation_for_resend_path():
    """重派路径只有 repo_key，期望 REpo_FULL_NAME 无前缀、OWNER/NAME 非空。"""
    from src.api.event_pipeline import build_task_env
    env = build_task_env("gitcode:acme-org/demo-portal", "coding", "12",
                         runtime_id=0, account="alice", issue_number="12")
    assert env["REPO_FULL_NAME"] == "acme-org/demo-portal"
    assert env["REPO_OWNER"] == "acme-org"
    assert env["REPO_NAME"] == "demo-portal"
    assert env["ACCOUNT"] == "alice"  # ACCOUNT 仍是触发人，与 owner 解耦
    assert env["REPO_OWNER"] != env["ACCOUNT"]


# ══════════════════════════════════════════════════════════════
# #1660 静态守卫：direct 分支不得再以 exec_account 派生 owner
# ══════════════════════════════════════════════════════════════
def test_1660_direct_executor_no_longer_derives_owner_from_exec_account():
    import src.runtime.direct_executor as de
    src = inspect.getsource(de)
    assert 'exec_account or repository).split' not in src, \
        "死灰复燃：又在用触发人账号拆 REPO_OWNER"
    assert '_derive_env(repository, repo_key)' in src


# ══════════════════════════════════════════════════════════════
# 已知缺陷固化（xfail strict）：autopilot 的 ACCOUNT = 仓库全名
# 修好后自动 XPASS 提醒摘除本用例
# ══════════════════════════════════════════════════════════════
@pytest.mark.xfail(strict=True, reason="已知：scheduler autopilot env ACCOUNT=repository（仓库全名当人）")
def test_known_defect_autopilot_account_is_not_repo_full_name():
    import src.runtime.scheduler as sc
    src = inspect.getsource(sc._execute_autopilot_agent)
    assert '"ACCOUNT": repository' not in src


# ══════════════════════════════════════════════════════════════
# #1691 event 字段口径
# ══════════════════════════════════════════════════════════════
def test_1691_event_payload_shape():
    from src.api.routes.webhook import _a2a_event_payload
    p = _a2a_event_payload(61889, "running", "coding", "#96")
    assert set(p) == {"seq", "status", "agent", "issue_id"}
    assert p["issue_id"] == "#96"
    p2 = _a2a_event_payload(61889, "running", "coding", "", created_at="2026-11-10 06:37:30")
    assert set(p2) == {"seq", "status", "agent", "issue_id", "created_at"}


def test_1691_success_dispatch_gets_running_event():
    from src.api.routes.webhook import _augment_a2a_dispatch_response
    result = _augment_a2a_dispatch_response({"status": "ok", "seq": 61889}, "coding", 96)
    assert result["event"] == {
        "seq": 61889, "status": "running", "agent": "coding", "issue_id": "#96"}


def test_1691_seq_zero_success_carries_no_event():
    """auto-select 无引擎/异常 → 事件已 _fail_event，ok+seq=0 不得谎报 running。"""
    from src.api.routes.webhook import _augment_a2a_dispatch_response
    assert "event" not in _augment_a2a_dispatch_response({"status": "ok", "seq": 0}, "coding", 96)


def test_1691_negative_seq_and_non_ok_untouched():
    from src.api.routes.webhook import _augment_a2a_dispatch_response
    assert "event" not in _augment_a2a_dispatch_response({"status": "ok", "seq": -3}, "coding", 96)
    assert _augment_a2a_dispatch_response({"status": "failed", "seq": 12}, "coding", 96) == \
        {"status": "failed", "seq": 12}
    assert _augment_a2a_dispatch_response(None, "coding", 96) is None


def test_1691_missing_or_string_seq_is_not_coerced():
    """陷阱路径：seq 缺失/字符串不得被强行补 event（宁缺不假）。"""
    from src.api.routes.webhook import _augment_a2a_dispatch_response
    assert "event" not in _augment_a2a_dispatch_response({"status": "ok"}, "coding", 96)
    assert "event" not in _augment_a2a_dispatch_response({"status": "ok", "seq": "61889"}, "coding", 96)


def test_1691_existing_event_not_overwritten():
    from src.api.routes.webhook import _augment_a2a_dispatch_response
    result = _augment_a2a_dispatch_response(
        {"status": "ok", "seq": 12, "event": {"seq": 12, "status": "queued"}}, "coding", 96)
    assert result["event"]["status"] == "queued"


def test_1691_running_is_dispatch_snapshot_not_db_truth():
    """契约固化：status=running 是派发瞬间快照，不是回查事件库真值。
    派发后立即失败时响应仍为 running —— CLI 必须回查 /api/a2a/status 才能定性。"""
    from src.api.routes.webhook import _augment_a2a_dispatch_response
    result = _augment_a2a_dispatch_response({"status": "ok", "seq": 7}, "sre", 0)
    assert result["event"]["status"] == "running"
    assert result["event"]["issue_id"] == ""
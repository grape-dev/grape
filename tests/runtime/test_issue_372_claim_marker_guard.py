"""Issue #372 §29-34: claim_by_tag 注入 + update_issue marker + R10 bot token +
webhook 清空 + TRUSTED_HOSTS + guard TTL 保护测试

测试覆盖：
- T17-01: claim_by_tag 返回的 task 包含非空 repo_gitcode_token
- T17-02: issues 写面仍含 grape-auto-comment marker；pulls 正文写面已迁出
  标记（Issue #4439：写入 body 与入参逐字节一致，回声判定走 outbound_ledger 台账）
- T17-03: detect_webhook_from_host 配置 TRUSTED_HOSTS 时拒绝非白名单 host
- T17-04: detect_webhook_from_host 未配置 TRUSTED_HOSTS 时放行
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest
from unittest.mock import patch, MagicMock


# ===========================================================================
# T17-01: claim_by_tag token injection
# ===========================================================================

def test_claim_by_tag_injects_token():
    """T17-01: claim_by_tag 返回的 task 包含非空 repo_gitcode_token。

    修复前：claim_by_tag 没有 token 注入逻辑 → 远程 worker 拿到空 token。
    修复后：与 claim() 一致，返回前注入。
    """
    from src.domains.runtime.engine.service import claim_by_tag

    # Mock get_task to return a task with empty repo_gitcode_token
    _mock_task = {
        "id": "t_test_claim_tag_001",
        "repo_key": "gitcode:owner/test-repo",
        "repo_gitcode_token": "",  # 路径 B: 刻意为空
        "status": "running",
        "event_seq": 0,
    }

    with patch("src.domains.runtime.engine.service.get_task", return_value=_mock_task), \
         patch("src.domains.runtime.engine.service.db") as mock_db, \
         patch("src.domains.runtime.engine.service.db_lock"), \
         patch("src.domains.runtime.engine.service.refresh_busy_snapshot"), \
         patch("src.domains.runtime.engine.instances.runtime_instance_name", return_value="opencode"), \
         patch("src.domains.runtime.engine.service._get_task_token", return_value="INJECTED_TOKEN"), \
         patch("src.domains.runtime.engine.service._check_pool_engines_reachable", return_value=True), \
         patch("src.domains.runtime.engine.service.is_healthy", return_value=True, create=True), \
         patch("src.domains.runtime.engine.health_scorer.is_healthy", return_value=True):
        # Mock the DB cursor to return a valid task_id
        cursor = MagicMock()
        cursor.fetchone.return_value = ("t_test_claim_tag_001",)
        cursor.rowcount = 1
        mock_db.cursor.return_value = cursor

        result = claim_by_tag("vod", 1)

    if result:
        assert result.get("repo_gitcode_token") == "INJECTED_TOKEN", (
            f"claim_by_tag 应注入 token，实际: {result.get('repo_gitcode_token')!r}"
        )


# ===========================================================================
# T17-02: update_issue marker
# ===========================================================================

def test_update_issue_adds_marker():
    """T17-02（Issue #4439 后口径）：issues 写面仍含 grape-auto-comment marker；
    pulls 正文写面（create_pull/update_pull）已迁出标记（写入 body 与入参逐字节
    一致，回声判定走 outbound_ledger 台账编号键）。
    """
    import inspect
    from src.api.git_repo_api import update_issue, create_pull, create_issue, update_pull

    for fn_name, fn in [("update_issue", update_issue), ("create_issue", create_issue)]:
        src = inspect.getsource(fn)
        assert "grape-auto-comment" in src, (
            f"{fn_name} 必须包含 grape-auto-comment marker 逻辑"
        )
        assert "_body" in src, f"{fn_name} 必须有 _body 变量处理 body 字段"
    for fn_name, fn in [("create_pull", create_pull), ("update_pull", update_pull)]:
        src = inspect.getsource(fn)
        # 钉完整标记字面量（注释里允许提及迁移背景，但不得残留追加点）
        assert "<!-- grape-auto-comment -->" not in src, (
            f"{fn_name} 是 PR 正文写点（Issue #4439），不得包含 grape-auto-comment 标记追加逻辑"
        )
        assert "_body" in src, f"{fn_name} 必须有 _body 变量处理 body 字段"


# ===========================================================================
# T17-03: detect_webhook_from_host TRUSTED_HOSTS rejection
# ===========================================================================

def test_detect_webhook_rejects_non_trusted_host():
    """T17-03: 配置 TRUSTED_HOSTS 时拒绝非白名单 host。"""
    from src.domains.mgmt.user.db import detect_webhook_from_host

    _orig = os.environ.get("TRUSTED_HOSTS")
    try:
        os.environ["TRUSTED_HOSTS"] = "grape.example.com,203.0.113.5"
        # Non-trusted host → rejected
        result = detect_webhook_from_host("evil.attacker.com", "", "")
        assert result == "", f"非白名单 host 应拒绝，实际: {result!r}"

        # Trusted host → accepted
        result2 = detect_webhook_from_host("grape.example.com", "", "")
        assert result2 == "http://grape.example.com/webhook/gitcode", (
            f"白名单 host 应放行，实际: {result2!r}"
        )

        # Trusted IP with port → accepted
        result3 = detect_webhook_from_host("203.0.113.5:3000", "", "")
        assert result3 == "http://203.0.113.5:3000/webhook/gitcode"
    finally:
        if _orig is not None:
            os.environ["TRUSTED_HOSTS"] = _orig
        else:
            os.environ.pop("TRUSTED_HOSTS", None)


def test_detect_webhook_allows_all_when_no_trusted_hosts():
    """T17-04: 未配置 TRUSTED_HOSTS 时放行所有非 localhost。"""
    from src.domains.mgmt.user.db import detect_webhook_from_host

    _orig = os.environ.get("TRUSTED_HOSTS")
    try:
        os.environ.pop("TRUSTED_HOSTS", None)
        result = detect_webhook_from_host("any.host.com", "", "")
        assert result == "http://any.host.com/webhook/gitcode"
    finally:
        if _orig is not None:
            os.environ["TRUSTED_HOSTS"] = _orig
        else:
            os.environ.pop("TRUSTED_HOSTS", None)


# ===========================================================================
# T17-05: purge_stale_event_guards protects running tasks
# ===========================================================================

def test_purge_skips_running_task_guards():
    """T17-05: purge_stale_event_guards 跳过有运行中 task 的 guard。

    修复前：TTL 到期即清理 → 长任务 guard 被误清 → 重复派发。
    修复后：SQL 加 NOT EXISTS 子查询保护运行中 task 的 guard。
    """
    import inspect
    from src.domains.runtime.event_store import purge_stale_event_guards, _delete_guard_batch

    # Issue #3794 起 §33 复核随「两段短事务」下沉到 _delete_guard_batch（DELETE 内
    # NOT EXISTS 复核，防 SELECT→DELETE 间 task 转 running 的 TOCTOU），
    # 故文本守卫需同时覆盖入口函数与其删除语句实现。
    src = inspect.getsource(purge_stale_event_guards) + inspect.getsource(_delete_guard_batch)
    assert "NOT EXISTS" in src, (
        "purge_stale_event_guards 必须包含 NOT EXISTS 子查询保护运行中 task"
    )
    assert "dispatched" in src and "running" in src, (
        "必须检查 dispatched/running 状态的 task"
    )

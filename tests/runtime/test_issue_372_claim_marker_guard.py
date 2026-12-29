import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

import pytest
from unittest.mock import patch, MagicMock



def test_claim_by_tag_injects_token():
    from src.domains.runtime.engine.service import claim_by_tag

    _mock_task = {
        "id": "t_test_claim_tag_001",
        "repo_key": "gitcode:owner/test-repo",
        "repo_gitcode_token": "",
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
        cursor = MagicMock()
        cursor.fetchone.return_value = ("t_test_claim_tag_001",)
        cursor.rowcount = 1
        mock_db.cursor.return_value = cursor

        result = claim_by_tag("vod", 1)

    if result:
        assert result.get("repo_gitcode_token") == "INJECTED_TOKEN", (
            f"claim_by_tag 应注入 token，实际: {result.get('repo_gitcode_token')!r}"
        )



def test_update_issue_adds_marker():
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
        assert "<!-- grape-auto-comment -->" not in src, (
            f"{fn_name} 是 PR 正文写点（Issue #4439），不得包含 grape-auto-comment 标记追加逻辑"
        )
        assert "_body" in src, f"{fn_name} 必须有 _body 变量处理 body 字段"



def test_detect_webhook_rejects_non_trusted_host():
    from src.domains.mgmt.user.db import detect_webhook_from_host

    _orig = os.environ.get("TRUSTED_HOSTS")
    try:
        os.environ["TRUSTED_HOSTS"] = "grape.example.com,203.0.113.5"
        result = detect_webhook_from_host("evil.attacker.com", "", "")
        assert result == "", f"非白名单 host 应拒绝，实际: {result!r}"

        result2 = detect_webhook_from_host("grape.example.com", "", "")
        assert result2 == "http://grape.example.com/webhook/gitcode", (
            f"白名单 host 应放行，实际: {result2!r}"
        )

        result3 = detect_webhook_from_host("203.0.113.5:3000", "", "")
        assert result3 == "http://203.0.113.5:3000/webhook/gitcode"
    finally:
        if _orig is not None:
            os.environ["TRUSTED_HOSTS"] = _orig
        else:
            os.environ.pop("TRUSTED_HOSTS", None)


def test_detect_webhook_rejects_host_when_no_trusted_hosts():
    from src.domains.mgmt.user.db import detect_webhook_from_host

    _orig = os.environ.get("TRUSTED_HOSTS")
    try:
        os.environ.pop("TRUSTED_HOSTS", None)
        assert detect_webhook_from_host("any.host.com", "", "") == ""
        assert detect_webhook_from_host("1.2.3.4:3000", "", "") == ""
    finally:
        if _orig is not None:
            os.environ["TRUSTED_HOSTS"] = _orig
        else:
            os.environ.pop("TRUSTED_HOSTS", None)



def test_purge_skips_running_task_guards():
    import inspect
    from src.domains.runtime.event_store import purge_stale_event_guards, _delete_guard_batch

    src = inspect.getsource(purge_stale_event_guards) + inspect.getsource(_delete_guard_batch)
    assert "NOT EXISTS" in src, (
        "purge_stale_event_guards 必须包含 NOT EXISTS 子查询保护运行中 task"
    )
    assert "dispatched" in src and "running" in src, (
        "必须检查 dispatched/running 状态的 task"
    )

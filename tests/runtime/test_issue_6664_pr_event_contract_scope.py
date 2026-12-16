"""Issue #6664：PR 事件任务不再被运行时环境契约误判缺 GRAPE_ISSUE_ID。

覆盖：
1. `pull_request_*` 事件（无数字 issue 卡片主键）不再报 GRAPE_ISSUE_ID 缺失；
2. `note_hook_pr` 同口径豁免；
3. 关联 Issue 解析失败（GRAPE_ISSUE_ID_RESOLVE_FAILED=1）时仍告警（真缺失不被吞）；
4. 带数字 issue 主键的 issue 域任务缺号仍告警（不因豁免收窄而假阴性）；
5. 豁免留痕 `scope=pr_event`。
"""
import os
import sys
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents import executor as ex  # noqa: E402

REPO = "gitcode:owner/test-6664-envcontract"
LABEL = "[Agent:qa|repo:owner/test-6664-envcontract] "


def _apply(env, event_type):
    warnings = []
    infos = []
    with patch.object(ex.log, "warning", lambda msg, *a, **k: warnings.append(str(msg))), \
            patch.object(ex.log, "info", lambda msg, *a, **k: infos.append(str(msg))), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="dev-base"), \
            patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
                  return_value=""):
        out = ex._apply_runtime_env_contract(
            env, event_type=event_type, repo_key=REPO, label=LABEL,
            backend_name="opencode")
    return out, " ".join(warnings), " ".join(infos)


def _base_env():
    return {"ACCOUNT": "alice", "GRAPE_WORK_BRANCH": "dev-base",
            "REPO_FULL_NAME": "owner/test-6664-envcontract",
            "REPO_OWNER": "owner", "REPO_NAME": "test-6664-envcontract"}


def test_pr_event_without_card_id_does_not_warn_issue_id():
    env = _base_env()
    _, warnings, _ = _apply(env, "pull_request_updated")
    assert "missing=GRAPE_ISSUE_ID" not in warnings


def test_note_hook_pr_event_without_card_id_does_not_warn_issue_id():
    env = _base_env()
    _, warnings, _ = _apply(env, "note_hook_pr")
    assert "missing=GRAPE_ISSUE_ID" not in warnings


def test_pr_event_with_resolve_failed_still_warns_issue_id():
    env = _base_env()
    env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] = "1"
    _, warnings, _ = _apply(env, "pull_request_updated")
    assert "missing=GRAPE_ISSUE_ID" in warnings, "关联 Issue 解析失败属真缺失，必须告警"


def test_issue_event_missing_card_id_still_warns():
    env = _base_env()
    env["ISSUE_NUMBER"] = "6664"
    _, warnings, _ = _apply(env, "issue_opened")
    assert "missing=GRAPE_ISSUE_ID" in warnings


def test_pr_event_exemption_is_logged_with_scope_field():
    env = _base_env()
    _, _, infos = _apply(env, "pull_request_updated")
    assert "scope=pr_event" in infos
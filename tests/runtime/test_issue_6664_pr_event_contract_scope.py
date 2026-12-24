"""Issue #6664：PR 事件任务不再被运行时环境契约误判缺 GRAPE_ISSUE_ID。

覆盖 PR 订阅派发的真实载体（a2a_event + `#pr_*` 伪号 / 无 Issue 标记）与
`pull_request_*` / `note_hook_pr` 事件类型两个豁免维度，并验证真缺失不被吞。
"""
import os
import sys
from unittest.mock import patch

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents import executor as ex  # noqa: E402
from src.domains.runtime.pipeline.event_pipeline import _inject_issue_pr_env  # noqa: E402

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
        ex._apply_runtime_env_contract(
            env, event_type=event_type, repo_key=REPO, label=LABEL,
            backend_name="opencode")
    return " ".join(warnings), " ".join(infos)


def _base_env():
    return {"ACCOUNT": "alice", "GRAPE_WORK_BRANCH": "dev-base",
            "REPO_FULL_NAME": "owner/test-6664-envcontract",
            "REPO_OWNER": "owner", "REPO_NAME": "test-6664-envcontract"}


def _pr_sub_env(evt):
    env = _base_env()
    with patch("src.domains.runtime.pipeline.event_pipeline.resolve_issue_card_id",
               return_value=""):
        _inject_issue_pr_env(env, evt, REPO)
    return env


def test_pr_subscription_dispatch_with_pr_ticket_does_not_warn_issue_id():
    env = _pr_sub_env({"type": "a2a_event", "event_type": "a2a_event",
                       "issue_id": "#pr_257_scene-a", "payload": {}})
    assert env.get("GRAPE_PR_TICKET_ID") == "pr_257_scene-a"
    warnings, infos = _apply(env, "a2a_event")
    assert "missing=GRAPE_ISSUE_ID" not in warnings
    assert "scope=pr_event" in infos


def test_pr_subscription_with_issue_number_missing_marker_does_not_warn():
    env = _base_env()
    env["ISSUE_NUMBER"] = ""
    env["ISSUE_NUMBER_MISSING"] = "1"
    warnings, _ = _apply(env, "a2a_event")
    assert "missing=GRAPE_ISSUE_ID" not in warnings


@pytest.mark.parametrize("event_type", ["pull_request_updated", "note_hook_pr"])
def test_pr_event_type_without_card_id_does_not_warn_issue_id(event_type):
    warnings, _ = _apply(_base_env(), event_type)
    assert "missing=GRAPE_ISSUE_ID" not in warnings


def test_pr_event_with_resolve_failed_still_warns_issue_id():
    env = _base_env()
    env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] = "1"
    warnings, _ = _apply(env, "pull_request_updated")
    assert "missing=GRAPE_ISSUE_ID" in warnings, "关联 Issue 解析失败属真缺失，必须告警"


def test_issue_event_missing_card_id_still_warns():
    env = _base_env()
    env["ISSUE_NUMBER"] = "6664"
    warnings, _ = _apply(env, "issue_opened")
    assert "missing=GRAPE_ISSUE_ID" in warnings
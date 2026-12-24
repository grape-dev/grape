"""Issue #6534：任务注入 GRAPE_ISSUE_ID 必须是内部 issue_id（≠ Issue number）。

覆盖：
1. issue_number 与内部主键不同时，注入内部主键而非编号；
2. 事件 issue_id 本身是内部主键时按主键沿用，不补建错误编号卡行；
3. 映射不一致时告警 + 溯源，不静默覆盖；
4. 解析失败不写空串、不把编号当兜底值；
5. build_task_env（重派/对话入队）与派发主路径取同一内部主键。
"""
import os
import sys

from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "../..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402
from src.domains.runtime.agents import executor as ex  # noqa: E402

REPO = "gitcode:owner/test-6534"


def _issue_evt(number="11"):
    return {"type": "issue_opened", "issue_id": f"#{number}"}


def test_inject_uses_internal_card_id_not_issue_number():
    env = {}
    with patch.object(ep, "resolve_issue_card_id", return_value="45064"), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="11"):
        ep._inject_issue_pr_env(env, _issue_evt("11"), REPO)
    assert env["ISSUE_NUMBER"] == "11"
    assert env["GRAPE_ISSUE_ID"] == "45064"
    assert env["GRAPE_ISSUE_ID"] != env["ISSUE_NUMBER"]
    assert env["GRAPE_ISSUE_ID_SOURCE"] == ep.ISSUE_ID_SOURCE_DB_NUMBER
    assert "GRAPE_ISSUE_ID_MISMATCH" not in env


def test_inject_never_uses_internal_id_column_as_issue_id():
    """issue_id 解析失败时不得回退读取主键列（会命中同号异行）。"""
    env = {}
    with patch.object(ep, "resolve_issue_card_id", return_value=""), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="11"), \
            patch("src.domains.runtime.issues_center.ensure_issue_task",
                  side_effect=RuntimeError("no row")):
        ep._inject_issue_pr_env(env, {"type": "a2a_event", "issue_id": "11"}, REPO)
    assert "GRAPE_ISSUE_ID" not in env
    assert env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] == "1"


def test_inject_mapping_mismatch_warns_and_keeps_resolved_id(caplog):
    env = {}
    with patch.object(ep, "resolve_issue_card_id", return_value="11"), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="45064"):
        with caplog.at_level("WARNING"):
            ep._inject_issue_pr_env(env, _issue_evt("11"), REPO)
    assert env["GRAPE_ISSUE_ID"] == "11", "不得用回读值静默覆盖解析结果"
    assert env["GRAPE_ISSUE_ID_MISMATCH"] == "1"
    assert any("mapping mismatch" in r.getMessage() for r in caplog.records)
    assert any("source=db:number" in r.getMessage() for r in caplog.records)


def test_inject_resolve_failure_never_writes_issue_number():
    env = {}
    with patch.object(ep, "resolve_issue_card_id", return_value=""), \
            patch.object(ep, "read_issue_number_by_card_id", return_value=""), \
            patch("src.domains.runtime.issues_center.ensure_issue_task",
                  side_effect=RuntimeError("no row")):
        ep._inject_issue_pr_env(env, _issue_evt("11"), REPO)
    assert "GRAPE_ISSUE_ID" not in env
    assert env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] == "1"
    assert env["ISSUE_NUMBER"] == "11"


def test_inject_pr_ticket_stays_out_of_issue_id_path():
    env = {}
    with patch.object(ep, "read_issue_number_by_card_id") as readback:
        ep._inject_issue_pr_env(
            env, {"type": "pull_request_opened", "issue_id": "#pr_257_default"}, REPO)
    readback.assert_not_called()
    assert "GRAPE_ISSUE_ID" not in env
    assert env["GRAPE_PR_TICKET_ID"] == "pr_257_default"


def test_build_task_env_resolves_same_card_id_for_redispatch():
    with patch.object(ep, "resolve_issue_card_id", return_value="45064"), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="11"):
        env = ep.build_task_env(REPO, "coding", "11", issue_number="11")
    assert env["ISSUE_NUMBER"] == "11"
    assert env["GRAPE_ISSUE_ID"] == "45064"
    assert env["GRAPE_ISSUE_ID"] != env["ISSUE_NUMBER"]
    assert env["GRAPE_ISSUE_ID_SOURCE"] == ep.ISSUE_ID_SOURCE_DB_NUMBER


def test_build_task_env_trusts_internal_issue_id_when_both_given():
    with patch.object(ep, "resolve_issue_card_id", return_value="99999"), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="11"):
        env = ep.build_task_env(REPO, "coding", "45064", issue_number="11")
    assert env["ISSUE_NUMBER"] == "11"
    assert env["GRAPE_ISSUE_ID"] == "45064"
    assert env["GRAPE_ISSUE_ID_SOURCE"] == ep.ISSUE_ID_SOURCE_DB_CARD


def test_build_task_env_redispatch_passes_event_issue_id_only():
    """重派/失败快照的调用形态：只传事件 issue_id（#N），仍解析内部主键。"""
    with patch.object(ep, "resolve_issue_card_id", return_value="45064"):
        env = ep.build_task_env(REPO, "coding", "#11")
    assert env["GRAPE_ISSUE_ID"] == "45064"
    assert env["GRAPE_ISSUE_ID"] != "11"
    assert env["GRAPE_ISSUE_ID_SOURCE"] == ep.ISSUE_ID_SOURCE_DB_NUMBER


def test_executor_fill_never_writes_issue_number_on_resolve_failure():
    env = {"ISSUE_NUMBER": "11", "ACCOUNT": "alice",
           "DEVOPS_EVENT_TYPE": "issue_opened"}
    with patch.object(ep, "resolve_issue_card_id", return_value=""), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="weekly-mys"):
        out = ex._apply_runtime_env_contract(
            env, event_type="issue_opened", account="alice", repo_key=REPO,
            label="[Agent:issue|repo:owner/test-6534] ", backend_name="opencode")
    assert "GRAPE_ISSUE_ID" not in out
    assert out["ISSUE_NUMBER"] == "11"


def test_executor_fill_records_resolved_source():
    env = {"ISSUE_NUMBER": "11", "ACCOUNT": "alice",
           "DEVOPS_EVENT_TYPE": "issue_opened"}
    with patch.object(ep, "resolve_issue_card_id", return_value="45064"), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="11"), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="weekly-mys"):
        out = ex._apply_runtime_env_contract(
            env, event_type="issue_opened", account="alice", repo_key=REPO,
            label="[Agent:issue|repo:owner/test-6534] ", backend_name="opencode")
    assert out["GRAPE_ISSUE_ID"] == "45064"
    assert out["GRAPE_ISSUE_ID_SOURCE"] == ep.ISSUE_ID_SOURCE_DB_NUMBER


def test_build_task_env_marks_resolve_failure_and_warns(caplog):
    with patch.object(ep, "resolve_issue_card_id", return_value=""):
        with caplog.at_level("WARNING"):
            env = ep.build_task_env(REPO, "coding", "#11")
    assert "GRAPE_ISSUE_ID" not in env
    assert env["GRAPE_ISSUE_ID_RESOLVE_FAILED"] == "1"
    assert any("GRAPE_ISSUE_ID resolve failed" in r.getMessage()
               for r in caplog.records)


def test_build_task_env_internal_pk_only_not_resolved_as_number():
    """只传内部主键时按主键注入，不能按编号列猜出另一个主键（错号注入）。"""
    with patch.object(ep, "resolve_issue_card_id", return_value="99999"), \
            patch.object(ep, "read_issue_number_by_card_id", return_value="11"):
        env = ep.build_task_env(REPO, "coding", "45064")
    assert env["GRAPE_ISSUE_ID"] == "45064"
    assert env["GRAPE_ISSUE_ID"] != "99999"
    assert env["GRAPE_ISSUE_ID_SOURCE"] == ep.ISSUE_ID_SOURCE_DB_CARD


def test_executor_marks_resolve_failure_and_warns(caplog):
    env = {"ISSUE_NUMBER": "11", "ACCOUNT": "alice",
           "DEVOPS_EVENT_TYPE": "issue_opened"}
    with patch.object(ep, "resolve_issue_card_id", return_value=""), \
            patch("src.domains.runtime.engine.repogit._read_scene_work_branch",
                  return_value="weekly-mys"):
        with caplog.at_level("WARNING"):
            out = ex._apply_runtime_env_contract(
                env, event_type="issue_opened", account="alice", repo_key=REPO,
                label="[Agent:issue|repo:owner/test-6534] ", backend_name="opencode")
    assert "GRAPE_ISSUE_ID" not in out
    assert out["GRAPE_ISSUE_ID_RESOLVE_FAILED"] == "1"
    assert any("GRAPE_ISSUE_ID resolve failed" in r.getMessage()
               for r in caplog.records)
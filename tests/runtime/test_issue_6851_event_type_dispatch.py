"""Issue #6851：派发层按真实事件来源统一注入 DEVOPS_EVENT_TYPE。

覆盖：
- ``resolve_dispatch_event_type``：evt 的 type / event_type、events 行按 seq 回查、
  chat 会话内在来源兜底、无法确定时返回空串（不臆造）；
- ``_apply_runtime_env_contract``：worker 传参为空时以 env 快照为真值、快照也为空时按
  event_seq 回查，并把结果回写 env（direct 与 worker 同源同口径）；
- 缺值时输出可检索的结构化告警 ``DEVOPS_EVENT_TYPE_MISSING``；
- 任务启动日志记录 env 键集合，且只留键名、不含敏感值；
- chat 会话 env（``chat_session_env_extra``）携带 ``DEVOPS_EVENT_TYPE=chat``。
"""
import os
import sys
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.pipeline import event_pipeline as ep
from src.api.chat_session_env import chat_session_env_extra
from src.domains.runtime.agents import executor as ex  # noqa: E402
from src.domains.runtime.pipeline import event_pipeline as ep  # noqa: E402
from src.api.chat_session_env import chat_session_env_extra  # noqa: E402

REPO = "gitcode:owner/test-6851"


class TestResolveDispatchEventType:
    @mock.patch("src.domains.runtime.event_store.event_type_for_seq", return_value="")
    def test_reads_evt_type_and_event_type(self, _seq):
        assert ep.resolve_dispatch_event_type({"type": "issue_opened"}) == "issue_opened"
        assert ep.resolve_dispatch_event_type({"event_type": "a2a_event"}) == "a2a_event"

    @mock.patch("src.domains.runtime.event_store.event_type_for_seq",
                return_value="issue_comment")
    def test_backfills_from_events_row_by_seq(self, _seq):
        assert ep.resolve_dispatch_event_type({}, seq=6851) == "issue_comment"

    @mock.patch("src.domains.runtime.event_store.event_type_for_seq", return_value="")
    def test_chat_falls_back_to_intrinsic_source(self, _seq):
        assert ep.resolve_dispatch_event_type({}, agent_type="chat") == "chat"

    @mock.patch("src.domains.runtime.event_store.event_type_for_seq", return_value="")
    def test_unknown_returns_empty_not_fabricated(self, _seq):
        assert ep.resolve_dispatch_event_type({}, seq=0, agent_type="coding") == ""


class TestApplyRuntimeEnvContractEventType:
    def test_env_snapshot_is_authoritative_when_param_empty(self):
        env = {"DEVOPS_EVENT_TYPE": "chat", "ACCOUNT": "u"}
        ex._apply_runtime_env_contract(env, event_type="", account="u",
                                       repo_key="chat:1", label="[Agent:chat] ",
                                       backend_name="opencode")
        assert env["DEVOPS_EVENT_TYPE"] == "chat"

    def test_param_overrides_snapshot_when_present(self):
        env = {"DEVOPS_EVENT_TYPE": ""}
        ex._apply_runtime_env_contract(env, event_type="a2a_event", account="u",
                                       repo_key=REPO, label="[Agent:coding] ",
                                       backend_name="opencode")
        assert env["DEVOPS_EVENT_TYPE"] == "a2a_event"

    @mock.patch("src.domains.runtime.event_store.event_type_for_seq",
                return_value="issue_opened")
    def test_backfills_from_event_seq_when_param_and_snapshot_empty(self, _seq):
        env = {}
        ex._apply_runtime_env_contract(env, event_type="", account="u",
                                       repo_key=REPO, label="[Agent:issue] ",
                                       backend_name="opencode", event_seq=42)
        assert env["DEVOPS_EVENT_TYPE"] == "issue_opened"

    def test_missing_emits_searchable_structured_alert(self):
        env = {}
        with mock.patch.object(ex.log, "warning") as warn:
            ex._apply_runtime_env_contract(env, event_type="", account="u",
                                           repo_key=REPO, label="[Agent:coding] ",
                                           backend_name="opencode", event_seq=0)
        text = " ".join(str(c.args[0]) for c in warn.call_args_list if c.args)
        assert "DEVOPS_EVENT_TYPE_MISSING" in text
        assert "seq=" in text and "task_id=" in text and "repo=" in text

    def test_missing_event_type_counted_once(self):
        env = {}
        with mock.patch(
            "src.domains.insight.observability.record_runtime_env_contract_missing"
        ) as record:
            ex._apply_runtime_env_contract(env, event_type="", account="u",
                                           repo_key=REPO, label="[Agent:coding] ",
                                           backend_name="opencode", event_seq=0)
        et_calls = [c for c in record.call_args_list
                    if len(c.args) >= 3 and c.args[2] == "DEVOPS_EVENT_TYPE"]
        assert len(et_calls) == 1


class TestTaskEnvKeysLog:
    def test_logs_key_names_without_sensitive_values(self):
        env = {"DEVOPS_EVENT_TYPE": "chat", "REPO_FULL_NAME": "o/r",
               "GRAPE_SESSION_TOKEN": "tk_super_secret_value"}
        with mock.patch.object(ex.log, "info") as info:
            ex._log_task_env_keys(env, label="[Agent:chat] ", backend_name="opencode")
        text = " ".join(str(c.args[0]) for c in info.call_args_list if c.args)
        for key in ("DEVOPS_EVENT_TYPE", "REPO_FULL_NAME", "GRAPE_SESSION_TOKEN"):
            assert key in text
        assert "tk_super_secret_value" not in text


class TestChatSessionEnvEventType:
    def test_chat_env_carries_event_type(self):
        env = chat_session_env_extra(99991, "conv-6851", "")
        assert env["DEVOPS_EVENT_TYPE"] == "chat"
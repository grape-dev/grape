"""Issue #5377：hermes coding 任务 edit-approval 调用日志归一 + tool_use 补齐。

根因：edit-approval（写权限审批）调用只发 `tool_call_update`（带 toolCallId
`edit-approval-*` + status），不预先发 `tool_call`，且无 name/title：
- `tool` 恒为 unknown（缓存空、title 空）；
- 无对应 `tool_use` 事件，无法还原审批的编辑内容。

本文件验证：
1. toolCallId 前缀归一为真实工具名 `edit-approval`；
2. 仅 finish 的 edit-approval 调用按 tool_call_id 幂等补齐 tool_use，形成 use/finish 事件对；
3. 已发过 tool_use 的调用不重复补发；
4. terminal/read/patch 等其他工具行为无回归；
5. 沙箱 acp_wrapper 同口径。
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import src.domains.runtime.engine.registry  # noqa: E402,F401 先触发（绕开 agents.__init__ 循环导入）
from src.domains.runtime.agents.acp_tool_names import (  # noqa: E402
    EDIT_APPROVAL_TOOL,
    resolve_tool_name,
    tool_name_from_call_id,
)
from src.domains.runtime.agents.hermes_acp import _HermesACPSimpleClient  # noqa: E402
from src.domains.runtime.agents.hwcloud_acp import _HwcloudACPSimpleClient  # noqa: E402
from src.domains.runtime.agents.aishell_acp import _AishellACPClient  # noqa: E402


class _FakeStdin:
    def write(self, data):
        pass

    def flush(self):
        pass


class _FakeStdout:
    pass


def _line(update: dict) -> str:
    return json.dumps({"jsonrpc": "2.0", "method": "session/update",
                       "params": {"sessionId": "s1", "update": update}})


def _mk_client(cls):
    messages = []
    client = cls(stdin=_FakeStdin(), stdout=_FakeStdout(), label="[test] ",
                 on_message=lambda t, c: messages.append((t, c)))
    return client, messages


def _edit_approval_update(tool_call_id="edit-approval-28", status="completed",
                          content=None):
    u = {"sessionUpdate": "tool_call_update", "toolCallId": tool_call_id,
         "status": status}
    if content is not None:
        u["content"] = content
    return u


class TestCallIdNormalization:
    def test_edit_approval_prefix_maps_to_real_name(self):
        assert tool_name_from_call_id("edit-approval-28") == EDIT_APPROVAL_TOOL
        assert tool_name_from_call_id("EDIT-APPROVAL-1") == EDIT_APPROVAL_TOOL

    def test_unknown_prefix_kept_empty(self):
        assert tool_name_from_call_id("read-1") == ""
        assert tool_name_from_call_id("") == ""
        assert tool_name_from_call_id(None) == ""

    def test_resolve_priority_call_id_after_title_parse(self):
        assert resolve_tool_name("", "", "edit-approval-1") == EDIT_APPROVAL_TOOL
        assert resolve_tool_name("read_file", "", "edit-approval-1") == "read_file"
        assert resolve_tool_name("", "terminal", "edit-approval-1") == "terminal"

    def test_resolve_without_call_id_unchanged(self):
        assert resolve_tool_name("", "") == "unknown"
        assert resolve_tool_name("", None) == "unknown"
        assert resolve_tool_name("", "✅ Tool 3") == "✅ Tool 3"


class TestHermesEditApproval:
    def test_finish_only_edit_approval_synthesizes_tool_use(self):
        client, messages = _mk_client(_HermesACPSimpleClient)
        client.handle_line(_line(_edit_approval_update(
            content=[{"type": "diff", "path": "a.py", "oldText": "x", "newText": "y"}])))

        types = [m[0] for m in messages]
        assert types == ["tool_use", "tool_finish"]
        use = messages[0][1]
        assert use["tool"] == EDIT_APPROVAL_TOOL
        assert use["tool_call_id"] == "edit-approval-28"
        assert use["input"] == {"path": "a.py", "old": "x", "new": "y"}
        finish = messages[1][1]
        assert finish["tool"] == EDIT_APPROVAL_TOOL
        assert finish["tool_call_id"] == "edit-approval-28"
        assert finish["text"] == "Tool edit-approval completed"

    def test_failed_edit_approval_also_paired(self):
        client, messages = _mk_client(_HermesACPSimpleClient)
        client.handle_line(_line(_edit_approval_update(status="failed")))
        assert [m[0] for m in messages] == ["tool_use", "tool_finish"]
        assert messages[1][1]["tool"] == EDIT_APPROVAL_TOOL

    def test_repeated_updates_are_idempotent(self):
        client, messages = _mk_client(_HermesACPSimpleClient)
        client.handle_line(_line(_edit_approval_update()))
        client.handle_line(_line(_edit_approval_update(status="failed")))
        uses = [m for m in messages if m[0] == "tool_use"]
        assert len(uses) == 1
        assert uses[0][1]["tool_call_id"] == "edit-approval-28"

    def test_normal_tool_has_no_duplicate_use(self):
        client, messages = _mk_client(_HermesACPSimpleClient)
        client.handle_line(_line({"sessionUpdate": "tool_call", "toolCallId": "t1",
                                  "title": "write_file",
                                  "rawInput": {"path": "a.md", "content": "x"}}))
        client.handle_line(_line({"sessionUpdate": "tool_call_update",
                                  "toolCallId": "t1", "status": "completed"}))
        uses = [m for m in messages if m[0] == "tool_use"]
        assert len(uses) == 1
        assert uses[0][1]["tool"] == "write_file"
        finishes = [m for m in messages if m[0] == "tool_finish"]
        assert finishes == [("tool_finish", {"text": "Tool write_file completed",
                                             "tool": "write_file",
                                             "tool_call_id": "t1"})]

    def test_unknown_non_edit_tool_not_synthesized(self):
        """非 edit-approval 的未知调用不补发 tool_use（保持既有口径，无回归）。"""
        client, messages = _mk_client(_HermesACPSimpleClient)
        client.handle_line(_line({"sessionUpdate": "tool_call_update",
                                  "toolCallId": "mystery-1", "status": "completed"}))
        assert [m[0] for m in messages] == ["tool_finish"]
        assert messages[0][1]["tool"] == "unknown"


class TestOtherAdaptersEditApproval:
    def _assert_paired(self, cls):
        client, messages = _mk_client(cls)
        client.handle_line(_line(_edit_approval_update("edit-approval-32")))
        assert [m[0] for m in messages] == ["tool_use", "tool_finish"]
        assert messages[0][1]["tool"] == EDIT_APPROVAL_TOOL
        assert messages[1][1]["tool"] == EDIT_APPROVAL_TOOL

    def test_hwcloud(self):
        self._assert_paired(_HwcloudACPSimpleClient)

    def test_aishell(self):
        self._assert_paired(_AishellACPClient)

    def test_other_tools_regression(self):
        for cls in (_HermesACPSimpleClient, _HwcloudACPSimpleClient, _AishellACPClient):
            client, messages = _mk_client(cls)
            client.handle_line(_line({"sessionUpdate": "tool_call", "toolCallId": "r1",
                                      "title": "read_file"}))
            client.handle_line(_line({"sessionUpdate": "tool_call_update",
                                      "toolCallId": "r1", "status": "completed"}))
            uses = [m for m in messages if m[0] == "tool_use"]
            assert len(uses) == 1
            assert uses[0][1]["tool"] == "read_file"
            assert [m for m in messages if m[0] == "tool_finish"][0][1]["tool"] == "read_file"


class TestACPWrapperEditApproval:
    def _notify(self, wrapper, update):
        wrapper._handle_notification({"jsonrpc": "2.0", "method": "session/update",
                                      "params": {"sessionId": "s1", "update": update}})

    def test_finish_only_edit_approval_synthesizes_use(self, monkeypatch):
        import src.domains.runtime.agents.sandbox.wrappers.acp_wrapper as aw
        emitted = []
        monkeypatch.setattr(aw, "emit_tool_use",
                            lambda tool, inp, tid="": emitted.append(
                                {"kind": "tool_use", "tool": tool, "input": inp,
                                 "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_tool_finish",
                            lambda content, tool="", tid="": emitted.append(
                                {"kind": "tool_finish", "content": content,
                                 "tool": tool, "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_text", lambda c: emitted.append(
            {"kind": "text", "content": c}))
        wrapper = aw.ACPWrapper(prompt="p", cwd=".", timeout=10)

        self._notify(wrapper, _edit_approval_update())
        kinds = [e["kind"] for e in emitted]
        assert kinds == ["tool_use", "tool_finish"]
        assert emitted[0]["tool"] == EDIT_APPROVAL_TOOL
        assert emitted[0]["tool_call_id"] == "edit-approval-28"
        assert emitted[1]["tool"] == EDIT_APPROVAL_TOOL
        assert emitted[1]["content"] == "Tool edit-approval completed"

    def test_repeated_updates_are_idempotent(self, monkeypatch):
        import src.domains.runtime.agents.sandbox.wrappers.acp_wrapper as aw
        emitted = []
        monkeypatch.setattr(aw, "emit_tool_use",
                            lambda tool, inp, tid="": emitted.append(
                                {"kind": "tool_use", "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_tool_finish",
                            lambda content, tool="", tid="": emitted.append(
                                {"kind": "tool_finish", "tool_call_id": tid}))
        monkeypatch.setattr(aw, "emit_text", lambda c: None)
        wrapper = aw.ACPWrapper(prompt="p", cwd=".", timeout=10)

        self._notify(wrapper, _edit_approval_update())
        self._notify(wrapper, _edit_approval_update(status="failed"))
        assert len([e for e in emitted if e["kind"] == "tool_use"]) == 1
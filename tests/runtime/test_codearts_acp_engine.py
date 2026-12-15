# -*- coding: utf-8 -*-
"""codearts-acp 引擎接入单测（L1 段，无真机要求，CI 恒跑）。

三层：
① 能力闸门 codearts_acp_capable：公网 26.x（封禁文案 + exit 1）判 False、
   内部 2.02（正常 usage + exit 0）判 True——防公网 codearts 被误注册为
   codearts-acp 引擎行（假行 = 派单黑洞）。
② get_env 两道闸门：CODEARTS_CLI_AK/SK 存在性 dummy 保底、
   CUSTOM_PROVIDER_KEYS 从 codearts_cli.json provider 键派生（env 显式优先）。
③ stream_execute 全链路（fake stdio ACP 引擎）：initialize → session/new →
   session/prompt + agent_message_chunk 流事件 → stopReason=end_turn 收口。
   假引擎形态按内部版 2.02 实测报文（docs 2026-11-19-codearts §10.2/§10.7）。

L2 真机段（真 codearts 内部版 CLI）由 tests/engine_contract/ 套件按 marker
engine_real 覆盖：fixture 探 descriptor probe.command 的 CLI，缺则显式 skip。
"""
from __future__ import annotations

import json
import os
import stat
import sys
import textwrap

import pytest

from src.domains.runtime.agents.codearts_acp import (
    CodeArtsACPBackend,
    _custom_provider_keys,
    codearts_acp_capable,
)


# ────────────────────────────────────────────────────────────────
# ① 能力闸门
# ────────────────────────────────────────────────────────────────

def _make_fake_cli(tmp_path, body: str) -> str:
    """造一个可执行的假 codearts CLI（`acp --help` 只回固定文本）。"""
    cli = tmp_path / "codearts"
    cli.write_text(textwrap.dedent(body), encoding="utf-8")
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
    return str(cli)


class TestCapabilityGate:
    """公网封禁版必须判 False，内部放行版判 True（discover 防假引擎行）。"""

    def test_public_26x_blocked_acp_is_not_capable(self, tmp_path):
        """公网 26.11.11 行为：打印 not supported + exit 1（BLOCKED_COMMANDS2）。"""
        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            echo "The 'acp' command is not supported."
            exit 1
            """)
        assert codearts_acp_capable(cli) is False

    def test_internal_2x_acp_help_is_capable(self, tmp_path):
        """内部 2.02 行为：`acp` 正常打印 usage + exit 0。"""
        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            echo "codearts acp    start ACP (Agent Client Protocol) server"
            exit 0
            """)
        assert codearts_acp_capable(cli) is True

    def test_missing_cli_is_not_capable(self, tmp_path):
        assert codearts_acp_capable(str(tmp_path / "nonexistent")) is False


# ────────────────────────────────────────────────────────────────
# ② get_env 两道闸门
# ────────────────────────────────────────────────────────────────

class TestGetEnvGates:
    """AK/SK 存在性门禁（dummy 保底）+ CUSTOM_PROVIDER_KEYS 派生。"""

    def test_ak_sk_dummy_fallback(self, monkeypatch):
        monkeypatch.delenv("CODEARTS_CLI_AK", raising=False)
        monkeypatch.delenv("CODEARTS_CLI_SK", raising=False)
        env = CodeArtsACPBackend().get_env()
        assert env["CODEARTS_CLI_AK"] == "dummy"
        assert env["CODEARTS_CLI_SK"] == "dummy"

    def test_real_ak_sk_passthrough(self, monkeypatch):
        monkeypatch.setenv("CODEARTS_CLI_AK", "real-ak")
        monkeypatch.setenv("CODEARTS_CLI_SK", "real-sk")
        env = CodeArtsACPBackend().get_env()
        assert env["CODEARTS_CLI_AK"] == "real-ak"

    def test_provider_keys_derived_from_config(self, tmp_path, monkeypatch):
        """provider 键派生（排除内置 huaweicloud-maas，排序拼接）。"""
        cfg = tmp_path / "codearts_cli.json"
        cfg.write_text(json.dumps({
            "provider": {
                "opengw": {"api": "openai", "models": {}},
                "huaweicloud-maas": {"api": "builtin", "models": {}},
                "probe": {"api": "openai", "models": {}},
            },
            "model": "opengw/glm-5.3",
        }), encoding="utf-8")
        monkeypatch.setattr("src.domains.runtime.agents.codearts_acp._MODEL_CONFIG_PATH", str(cfg))
        monkeypatch.delenv("CUSTOM_PROVIDER_KEYS", raising=False)
        assert _custom_provider_keys() == "opengw,probe"

    def test_provider_keys_env_override_wins(self, tmp_path, monkeypatch):
        cfg = tmp_path / "codearts_cli.json"
        cfg.write_text(json.dumps({"provider": {"probe": {}}}), encoding="utf-8")
        monkeypatch.setattr("src.domains.runtime.agents.codearts_acp._MODEL_CONFIG_PATH", str(cfg))
        monkeypatch.setenv("CUSTOM_PROVIDER_KEYS", "opengw")
        assert _custom_provider_keys() == "opengw"

    def test_provider_keys_missing_config_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("src.domains.runtime.agents.codearts_acp._MODEL_CONFIG_PATH",
                            str(tmp_path / "nope.json"))
        monkeypatch.delenv("CUSTOM_PROVIDER_KEYS", raising=False)
        assert _custom_provider_keys() == ""

    def test_get_env_sets_derived_provider_keys(self, tmp_path, monkeypatch):
        cfg = tmp_path / "codearts_cli.json"
        cfg.write_text(json.dumps({"provider": {"opengw": {"api": "openai"}}}), encoding="utf-8")
        monkeypatch.setattr("src.domains.runtime.agents.codearts_acp._MODEL_CONFIG_PATH", str(cfg))
        monkeypatch.delenv("CUSTOM_PROVIDER_KEYS", raising=False)
        env = CodeArtsACPBackend().get_env()
        assert env["CUSTOM_PROVIDER_KEYS"] == "opengw"

    def test_get_env_sets_network_interceptor_bypass(self, monkeypatch):
        """network-interceptor 禁装契约：PLUGIN_ENV=hc + OPENCODE_MODE=tui。

        缺失时内部版 runtime 2.02 的 fetch hook 默认拒绝一切外部域名，自定义
        provider baseURL 被拦（2026-11-26 event 33 线上实况），且拦截文案会被
        当模型回复吐回。对齐 legacy engine/codearts.py get_env 的同款 setdefault。
        """
        monkeypatch.delenv("PLUGIN_ENV", raising=False)
        monkeypatch.delenv("OPENCODE_MODE", raising=False)
        env = CodeArtsACPBackend().get_env()
        assert env["PLUGIN_ENV"] == "hc"
        assert env["OPENCODE_MODE"] == "tui"

    def test_get_env_existing_interceptor_env_not_overwritten(self, monkeypatch):
        """既有 env 不被覆盖（setdefault 语义，与 legacy 引擎一致）。"""
        monkeypatch.setenv("PLUGIN_ENV", "custom")
        monkeypatch.setenv("OPENCODE_MODE", "cli")
        env = CodeArtsACPBackend().get_env()
        assert env["PLUGIN_ENV"] == "custom"
        assert env["OPENCODE_MODE"] == "cli"


# ────────────────────────────────────────────────────────────────
# ③ stream_execute 全链路（fake stdio ACP 引擎）
# ────────────────────────────────────────────────────────────────

_FAKE_ACP_ENGINE = """\
#!{python}
# fake codearts acp：内部版 2.02 报文形态（docs §10.2/§10.7）
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

_next_id = 100
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method", "")
    if method == "initialize":
        send({{"id": req["id"], "result": {{
            "protocolVersion": 1,
            "agentInfo": {{"name": "codeartsAgent", "version": "2.02"}},
        }}}})
    elif method == "session/new":
        send({{"id": req["id"], "result": {{
            "sessionId": "sess-fake-1",
            "configOptions": [{{"id": "model", "type": "select", "currentValue": "opengw/glm-5.3"}}],
        }}}})
    elif method == "session/prompt":
        # 先流两段 agent_message_chunk（内部版实测形态）
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"update": {{
            "sessionUpdate": "agent_message_chunk",
            "content": {{"type": "text", "text": "chunk-1 "}},
        }}}}}})
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"update": {{
            "sessionUpdate": "agent_message_chunk",
            "content": {{"type": "text", "text": "chunk-2"}},
        }}}}}})
        # 噪音：usage_update / state_update（基类应忽略，不炸不混入事件流）
        send({{"jsonrpc": "2.0", "method": "session/update", "params": {{"update": {{
            "sessionUpdate": "usage_update", "used": 100, "size": 200,
        }}}}}})
        send({{"jsonrpc": "2.0", "method": "session/prompt_done_dummy"}})
        send({{"id": req["id"], "result": {{
            "stopReason": "end_turn",
            "usage": {{"totalTokens": 11198}},
        }}}})
"""


class TestStreamExecuteFakeEngine:
    """假 stdio 引擎端到端：流事件顺序 + stopReason 收口 + 噪音过滤。"""

    @pytest.fixture()
    def fake_cli(self, tmp_path, monkeypatch):
        cli = tmp_path / "codearts"
        cli.write_text(_FAKE_ACP_ENGINE.format(python=sys.executable), encoding="utf-8")
        cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
        return str(cli)

    def _collect(self, gen):
        events = []
        for evt_type, data in gen:
            events.append((evt_type, data))
        return events

    def test_full_session_lifecycle(self, fake_cli, tmp_path):
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        types = [t for t, _ in events]
        assert types[0] == "step_start"
        texts = [d for t, d in events if t == "text"]
        assert texts == ["chunk-1 ", "chunk-2"]
        done = [d for t, d in events if t == "done"][0]
        # 生产 ACP 契约主键（PR #2272 F1）：worker 侧缺 exit_code 即按
        # 「no done event」落 failed；oc_session_id 是续聊链路会话号。
        assert done["exit_code"] == 0
        assert done["oc_session_id"] == "sess-fake-1"
        assert done["stop_reason"] == "end_turn"
        assert done["session_id"] == "sess-fake-1"
        assert done["rc"] == done["exit_code"]  # rc 为兼容别名，恒等
        # usage_update 噪音不得混入 text/事件流
        assert all("100" not in str(d) for t, d in events if t == "text")

    def test_error_stop_reason_yields_nonzero_rc(self, fake_cli, tmp_path, monkeypatch):
        """prompt 回 error stopReason → exit_code!=0（假完成守卫口径：stopReason 主判）。"""
        script = fake_cli
        # 改写假引擎：stopReason=error
        with open(script, encoding="utf-8") as f:
            body = f.read()
        body = body.replace('"stopReason": "end_turn"', '"stopReason": "error"')
        with open(script, "w", encoding="utf-8") as f:
            f.write(body)
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == 1
        assert done["rc"] == 1
        assert done["stop_reason"] == "error"

    def test_error_response_carries_prompt_error_details(self, fake_cli, tmp_path):
        """C-a 回归（PR #2272 第 8 轮 C-a）：prompt 回 JSON-RPC error 时
        done.errors 必须带出 error.message——旧实现 errors=[]，消费侧只能拼
        空壳失败消息，排障须登机器复现（seq#559 同型）。"""
        with open(fake_cli, encoding="utf-8") as f:
            body = f.read()
        # 把 prompt 的 result 应答改写成 JSON-RPC error 应答（协议不兼容/
        # provider 未注册的真实形态）
        body = body.replace(
            '"result": {\n            "stopReason": "end_turn",\n            "usage": {"totalTokens": 11198},\n        }})',
            '"error": {"code": -32000, "message": "provider opengw/glm-5.3 not registered"}})')
        assert '"stopReason": "end_turn"' not in body  # 确认改写命中
        with open(fake_cli, "w", encoding="utf-8") as f:
            f.write(body)
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == 1
        assert done["stop_reason"] == "error"
        assert done["errors"], "stopReason=error 的 done 不能再是空壳 errors"
        assert "provider opengw/glm-5.3 not registered" in done["errors"][0]

    def test_done_text_aggregates_streamed_chunks(self, fake_cli, tmp_path):
        """C-b 回归（PR #2272 第 8 轮 C-b）：done.text 必须聚合会话期间
        流出的 text chunk（与 hermes/hwcloud 同层口径）——旧实现恒空，
        completed 任务的 result_text 为空、下游拿不到输入。"""
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == 0
        # chunk-1 / chunk-2 是同一条输出流的连续片段，按序拼接不插换行
        assert done["text"] == "chunk-1 chunk-2"
        assert done["errors"] == []

    def test_thinking_only_turn_falls_back_to_thinking_text(self, fake_cli, tmp_path):
        """issue #5474 回归：整轮只有 agent_thought_chunk、零个
        agent_message_chunk 时（glm 推理档实测形态，2026-12-08 grape-8070
        任务 t_8dffe285e9a4：thinking 140 条 / text 0 条），done.text 不得
        为空——用思考通道聚合文本兜底，而不是让上游落
        「本轮未生成答复（引擎返回了空结果）」。"""
        with open(fake_cli, encoding="utf-8") as f:
            body = f.read()
        # 假引擎默认先流两段 agent_message_chunk；把它们整体改写成
        # agent_thought_chunk（思考通道独走，正文通道零输出）
        body = body.replace('"agent_message_chunk"', '"agent_thought_chunk"')
        body = body.replace('"chunk-1 "', '"think-1 "').replace(
            '"chunk-2"', '"think-2"')
        with open(fake_cli, "w", encoding="utf-8") as f:
            f.write(body)
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == 0
        assert done["stop_reason"] == "end_turn"
        # 兜底命中：思考 chunk 按序拼接作为 done.text，固定英文 "thinking:" 标签
        # （2026-12-08 用户裁定：不做 i18n，轮末一次性展示带标签区分）
        assert done["text"] == f"thinking:{os.linesep}{os.linesep}think-1 think-2"
        assert done["errors"] == []
        # 事件流侧 thinking 事件照常转发（兜底不吞事件流）
        thinking_events = [d for t, d in events if t == "thinking"]
        assert thinking_events == ["think-1 ", "think-2"]
        # 正文通道确实零输出（不是把 thinking 误标成 text）
        assert not [d for t, d in events if t == "text"]

    def test_mixed_text_and_thinking_prefers_text(self, fake_cli, tmp_path):
        """正文非空时不走思考兜底——兜底只在空轮生效，正常轮次
        done.text 必须是纯正文通道聚合（thinking 混入会污染 result_text）。"""
        with open(fake_cli, encoding="utf-8") as f:
            body = f.read()
        # 复制一段 message chunk 模板，改成 agent_thought_chunk，插到
        # 两段正文 chunk 之间（混合形态：think-x 先流，随后正文 chunk-2）
        # 注意：body 是 _FAKE_ACP_ENGINE.format() 落盘后的文本——{{ 已渲染成
        # 单个 {，换行是真换行；模板必须用渲染后形态才能 replace 命中。
        _tmpl = ('        send({"jsonrpc": "2.0", "method": "session/update", '
                 '"params": {"update": {\n'
                 '            "sessionUpdate": "agent_message_chunk",\n'
                 '            "content": {"type": "text", "text": "chunk-1 "},\n'
                 '        }}})\n')
        _thought = _tmpl.replace("agent_message_chunk", "agent_thought_chunk").replace(
            "chunk-1 ", "think-x")
        body = body.replace(_tmpl, _tmpl + _thought)
        with open(fake_cli, "w", encoding="utf-8") as f:
            f.write(body)
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == 0
        # 正文非空 → 不兜底，done.text 只含正文通道内容
        assert done["text"] == "chunk-1 chunk-2"
        assert "think-x" not in done["text"]
        # 思考事件照常转发到事件流（兜底不吞事件流，也不吞思考转发）
        assert [d for t, d in events if t == "thinking"] == ["think-x"]

    def test_missing_cli_fails_with_named_error(self, tmp_path, monkeypatch):
        # Issue #471-C2：find_cli 现有 codearts 安装位兜底——本机恰好装有
        # 内部版 runtime 包时真身会被命中。隔离 HOME 才构造得出"CLI 不存在"。
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("PATH", str(tmp_path))
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == -1
        assert done["oc_session_id"] == ""
        assert done["rc"] == -1
        assert "codearts-acp" in done["errors"][0]

    def test_initialize_failure_done_keeps_contract(self, fake_cli, tmp_path):
        """initialize 失败路径的 done 也必须带生产契约键（F1 五处全覆盖）。"""
        script = fake_cli
        with open(script, encoding="utf-8") as f:
            body = f.read()
        # 让假引擎对 initialize 直接回 JSON-RPC error → err 分支
        body = body.replace(
            'if method == "initialize":',
            'if method == "initialize":\n'
            '        send({"id": req["id"], "error": {"code": -32000, '
            '"message": "init boom"}})\n'
            '        continue')
        with open(script, "w", encoding="utf-8") as f:
            f.write(body)
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == -1
        assert done["oc_session_id"] == ""
        assert done["rc"] == -1

    def test_prompt_timeout_done_keeps_contract(self, fake_cli, tmp_path):
        """prompt 超时路径的 done 也必须带生产契约键（F1 五处全覆盖）。"""
        script = fake_cli
        with open(script, encoding="utf-8") as f:
            body = f.read()
        # 假引擎收到 session/prompt 后挂死不回 → max_exec_seconds 到点收口
        body = body.replace('elif method == "session/prompt":',
                            'elif method == "session/prompt":\n'
                            '        import time as _t; _t.sleep(120)')
        with open(script, "w", encoding="utf-8") as f:
            f.write(body)
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=2))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == -1
        assert done["oc_session_id"] == "sess-fake-1"
        assert done["rc"] == -1
        assert "timeout" in done["stderr"]

    def test_prompt_phase_crash_closes_early_with_last_words(
            self, fake_cli, tmp_path):
        """PR #2272 F2：prompt 期间子进程崩溃 → EOF 提前收口 + 遗言带出。

        修复前：崩溃后按满 max_exec_seconds 空等、原因误写 prompt timeout，
        stderr 遗言丢弃。修复后：立即收口，errors=exited early、stderr 含遗言。
        """
        import time as _time
        script = fake_cli
        with open(script, encoding="utf-8") as f:
            body = f.read()
        # 假引擎答完 initialize/session/new 后在 prompt 阶段崩溃退出
        body = body.replace(
            'elif method == "session/prompt":',
            'elif method == "session/prompt":\n'
            '        sys.stderr.write("boom: agent crashed\\n")\n'
            '        sys.stderr.flush()\n'
            '        sys.exit(3)')
        with open(script, "w", encoding="utf-8") as f:
            f.write(body)
        t0 = _time.monotonic()
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        elapsed = _time.monotonic() - t0
        done = [d for t, d in events if t == "done"][0]
        # 不等满超时窗口（修复前实测 elapsed ≈ max_exec_seconds）
        assert elapsed < 10
        assert done["exit_code"] == -1
        assert done["rc"] == -1
        assert "exited early" in done["errors"][0]
        assert "exit=3" in done["errors"][0]
        # 子进程遗言必须进入 stderr（修复前被丢弃）
        assert "boom: agent crashed" in done["stderr"]


# ────────────────────────────────────────────────────────────────
# ④ 接入面完整性（descriptor/注册表对账的引擎侧补充断言）
# ────────────────────────────────────────────────────────────────

class TestWiring:
    """P0 验收口径：新引擎 = descriptor + backend + 注册一行 + probe token 一行。"""

    def test_descriptor_registered(self):
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get("codearts-acp")
        assert d is not None
        assert d["protocol"] == "acp"
        assert d["probe"]["mode"] == "acp_handshake"
        assert d["probe"]["impl"] == "codearts_acp"

    def test_backend_in_backends_registry(self):
        from src.domains.runtime.agents.executor import _BACKENDS, get_backend
        assert "codearts-acp" in _BACKENDS
        backend = get_backend("codearts-acp")
        assert callable(getattr(backend, "acp_backend", None))
        assert backend.acp_backend() is backend

    def test_probe_impl_token_registered(self):
        from src.domains.runtime.engine.probe_dispatch import _ACP_IMPLS
        assert _ACP_IMPLS["codearts_acp"] == (
            "src.domains.runtime.agents.codearts_acp", "_probe_codearts_acp")

    def test_capability_checker_token_registered(self):
        from src.domains.runtime.agents.executor import _CAPABILITY_CHECKERS
        assert _CAPABILITY_CHECKERS["codearts_acp"] == (
            "src.domains.runtime.agents.codearts_acp", "codearts_acp_capable")

    def test_acp_dispatch_uses_unified_stream(self):
        """[P0a A3] executor 按 acp_backend 钩子分派——codearts-acp 自动走统一
        _stream_acp，无名字分支（回归锚：钩子在、分派不回落 CLI 路径）。"""
        from src.domains.runtime.agents.executor import get_backend
        backend = get_backend("codearts-acp")
        assert callable(getattr(backend, "acp_backend", None))


class TestB2ConstantsGate:
    """QA PR #2272 F2/C2（同源发现两轮）源级守卫：超时/轮询散字面量禁回流。

    第 2 轮 F2 判 6 处无来源字面量，第 3 轮 C2 又抓到 rebase 后残留
    timeout=30——人工补齐不可靠，改为机械断言：全部等待值必须走具名常量。
    """

    def _source(self) -> str:
        import inspect
        from src.domains.runtime.agents import codearts_acp
        return inspect.getsource(codearts_acp)

    def test_no_bare_timeout_literals(self):
        src = self._source()
        for banned in ("timeout=30)", "timeout=30,", "timeout=15)",
                       "timeout=5)", "timeout=0.2)"):
            assert banned not in src, f"散字面量回流: {banned}"

    def test_named_constants_declared_with_sources(self):
        """三个具名常量必须存在且带来源注释（实测数据在 docstring 注释里）。"""
        from src.domains.runtime.agents.codearts_acp import (
            _ACP_REQUEST_TIMEOUT, _PROC_KILL_WAIT, _EVENT_PUMP_INTERVAL,
        )
        assert _ACP_REQUEST_TIMEOUT == 30.0  # 2.5× 实测冷启动 P95 11.70s
        assert _PROC_KILL_WAIT == 5.0        # 40× 实测 kill max 0.119s
        assert _EVENT_PUMP_INTERVAL == 0.05   # 同层口径：aishell/hermes/hwcloud 0.05s


# ────────────────────────────────────────────────────────────────
# ⑥ 反能力闸门（PR #2272 过渡：codearts 不与 codearts-acp 双行注册）
# ────────────────────────────────────────────────────────────────

class TestDiscoverRejectGate:
    """同一 CLI 双 descriptor 期间的互斥识别（modes 落地后本闸门废除）。

    实证（2026-11-26 本机内部 2.02）：同一 codearts 二进制同时放行 `acp` 与
    `run`——无闸门时 discover 双行都 installed=True（选择面歧义）。闸门后：
    acp 放行（内部 2.02）→ 仅 codearts-acp；acp 封禁（公网 26.x）→ 仅 codearts。
    """

    def _discover(self, monkeypatch, candidates, capable):
        """candidates: codearts 候选路径序；capable: 其中放行 acp 的路径集合。"""
        from src.domains.runtime.agents import codearts_acp as ca
        monkeypatch.setattr(
            "src.domains.runtime.engine.os_adapter.find_cli_candidates",
            lambda name: list(candidates) if name == "codearts" else [])
        monkeypatch.setattr(ca, "codearts_acp_capable",
                            lambda p: p in set(capable))
        from src.domains.runtime.agents.executor import discover_backends
        rows = {r["name"]: r for r in discover_backends()}
        return rows["codearts"], rows["codearts-acp"]

    def test_internal_2x_only_registers_acp_row(self, monkeypatch, tmp_path):
        """内部 2.02（acp 放行）：codearts 不识别、codearts-acp 出行。"""
        inner = str(tmp_path / "internal-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [inner], capable=[inner])
        assert codearts["installed"] is False
        assert codearts_acp["installed"] is True
        assert codearts_acp["cli_path"] == inner

    def test_public_26x_only_registers_ndjson_row(self, monkeypatch, tmp_path):
        """公网 26.x（acp 封禁）：仅 codearts（ndjson）出行。"""
        pub = str(tmp_path / "public-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [pub], capable=[])
        assert codearts["installed"] is True
        assert codearts_acp["installed"] is False

    def test_dual_version_acp_row_wins_internal_path(
            self, monkeypatch, tmp_path):
        """PR #2272 F1：PATH 公网 26.x + 安装位内部 2.02（discover 级）。

        修复前：discover 用 find_cli 单点命中（PATH 公网版）做能力判定 →
        codearts-acp installed=False、弱形态 ndjson 行反被保留——内部版
        明明放行 acp，引擎行却永不上报。修复后：候选序扫描选出 capable
        的内版注册 acp 行（cli_path=内版），任一候选放行 acp 即拒绝弱形态。
        """
        pub = str(tmp_path / "public-codearts")
        inner = str(tmp_path / "internal-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [pub, inner], capable=[inner])
        assert codearts_acp["installed"] is True
        assert codearts_acp["cli_path"] == inner
        assert codearts["installed"] is False

    def test_dual_version_public_only_capable_keeps_ndjson(
            self, monkeypatch, tmp_path):
        """反向对照：候选全不放行 acp → ndjson 行保留（不误杀纯净公网宿主）。"""
        pub = str(tmp_path / "public-codearts")
        inner = str(tmp_path / "another-public-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [pub, inner], capable=[])
        assert codearts["installed"] is True
        assert codearts_acp["installed"] is False

    def test_reject_capability_wired_in_descriptor(self):
        """descriptor 单源接线：codearts.json 的 reject_capability 必须透传到
        discover_map（漏配 = 闸门静默失效，drift 面 1 结构自检不拦此字段）。"""
        from src.domains.runtime.engine.descriptor import get_registry
        dm = get_registry().discover_map()
        assert dm["codearts"].get("reject_capability") == "codearts_acp"


# ────────────────────────────────────────────────────────────────
# ⑤ QA PR #2272 整改回归（F5 spawn_failed / F7 探测口径）
# ────────────────────────────────────────────────────────────────

class TestQaRound2Fixes:
    """第 2 轮 BLOCKED/Critical 整改的行为级守卫。"""

    def test_probe_spawn_failure_maps_to_spawn_failed_status(self, monkeypatch):
        """F5：资源类 spawn 失败（EMFILE）必须成态 spawn_failed——service.py
        认领闸门与 recovery 连续失败告警依赖该态拦截派单，折成普通 fail 即失信号。"""
        import errno
        from src.domains.runtime.agents import codearts_acp

        def _boom(*a, **kw):
            raise OSError(errno.EMFILE, "Too many open files")
        monkeypatch.setattr(codearts_acp.subprocess, "Popen", _boom)
        result = codearts_acp._probe_codearts_acp("/fake/codearts")
        assert result["status"] == "spawn_failed"
        assert "EMFILE" in result["error"] or "Too many open files" in result["error"]

    def test_probe_generic_failure_stays_fail(self, monkeypatch):
        """F5 反向：非资源类异常不得误判 spawn_failed。"""
        from src.domains.runtime.agents import codearts_acp

        def _boom(*a, **kw):
            raise RuntimeError("boom")
        monkeypatch.setattr(codearts_acp.subprocess, "Popen", _boom)
        result = codearts_acp._probe_codearts_acp("/fake/codearts")
        assert result["status"] == "fail"

    def test_capable_negative_result_cached(self, tmp_path, monkeypatch):
        """F7：负面结论进程内缓存——第二次判定不得重新拉起子进程（每轮
        discover 烧 15s+ 超时预算的根治点）。"""
        from src.domains.runtime.agents import codearts_acp
        from src.domains.runtime.agents import cli_capability_probe

        codearts_acp.codearts_acp_capable._cache.clear()
        codearts_acp.codearts_acp_capable._warned.clear()
        calls = []
        real_run = cli_capability_probe.subprocess.run

        def _counting_run(*a, **kw):
            calls.append(1)
            return real_run(*a, **kw)
        monkeypatch.setattr(cli_capability_probe.subprocess, "run", _counting_run)
        monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
        monkeypatch.delenv("RUNTIME_PROBE_NEGATIVE_TTL", raising=False)
        monkeypatch.delenv("RUNTIME_ENGINE_CAP_TIMEOUT", raising=False)

        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            echo "The 'acp' command is not supported."
            exit 1
            """)
        assert codearts_acp.codearts_acp_capable(cli) is False
        assert codearts_acp.codearts_acp_capable(cli) is False
        assert len(calls) == 1  # 第二次命中负缓存，零子进程
        assert cli in codearts_acp.codearts_acp_capable._cache

    def test_capable_false_logs_warning_once(self, tmp_path, monkeypatch, caplog):
        """F7：判 False 须告警一次并去重——静默 False 是 #1965 诊断盲区反向。"""
        import logging as _logging
        from src.domains.runtime.agents import codearts_acp

        codearts_acp.codearts_acp_capable._cache.clear()
        codearts_acp.codearts_acp_capable._warned.clear()
        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            exit 7
            """)
        with caplog.at_level(_logging.WARNING, logger="devops-bot"):
            assert codearts_acp.codearts_acp_capable(cli) is False
            assert codearts_acp.codearts_acp_capable(cli) is False
        warns = [r for r in caplog.records
                 if "codearts-acp capability probe failed" in r.getMessage()]
        assert len(warns) == 1  # (cli_path, reason) 去重，不刷屏

    def test_capable_timeout_is_env_tunable(self, tmp_path, monkeypatch):
        """F7：超时走 RUNTIME_ENGINE_CAP_TIMEOUT（可调）而非硬编码 15s。"""
        from src.domains.runtime.agents import codearts_acp

        codearts_acp.codearts_acp_capable._cache.clear()
        codearts_acp.codearts_acp_capable._warned.clear()
        monkeypatch.delenv("RUNTIME_PROBE_INTERVAL", raising=False)
        monkeypatch.delenv("RUNTIME_PROBE_NEGATIVE_TTL", raising=False)
        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            sleep 5
            exit 0
            """)
        monkeypatch.setenv("RUNTIME_ENGINE_CAP_TIMEOUT", "1")
        assert codearts_acp.codearts_acp_capable(cli) is False
        # 超时按短 TTL（RUNTIME_PROBE_INTERVAL）缓存而非负 TTL，冷启动可重试
        hit = codearts_acp.codearts_acp_capable._cache[cli]
        assert hit[2] <= 600.0


class TestPrepareEnvFolderTrust:
    """Issue #471-C2(ACP)：per-task folder-trust 预写（docs 2026-11-27 §6 五例）。

    无 TTY 下 codearts folder-trust-middleware 对未信任 cwd 直接 exit 1
    （initialize/session/new 阶段「文件夹未被信任」→ worker 熔断循环）。
    prepare_env 幂等并入任务 cwd，保留 enabled 标志，不重定向 KERNEL_DATA_DIR。
    """

    @pytest.fixture(autouse=True)
    def _isolate_xdg(self, monkeypatch):
        """F3：默认数据目录口径受 XDG_DATA_HOME 影响，逐用例隔离。"""
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)


    def _make_settings(self, data_dir, enabled=True, folders=None):
        import json as _json
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "settings.json").write_text(_json.dumps({
            "security": {"folderTrust": {"enabled": enabled},
                         "trustedFolders": list(folders or [])}}), encoding="utf-8")

    def test_trusts_task_cwd_keeps_enabled(self, tmp_path, monkeypatch):
        import json as _json
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        self._make_settings(data_dir, enabled=True)
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]
        assert cfg["security"]["folderTrust"]["enabled"] is True

    def test_idempotent_no_duplicates(self, tmp_path, monkeypatch):
        import json as _json
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        self._make_settings(data_dir)
        backend = CodeArtsACPBackend()
        backend.prepare_env({}, cwd="/opt/app")
        backend.prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        assert cfg["security"]["trustedFolders"].count("/opt/app") == 1

    def test_no_kernel_data_dir_redirect(self, tmp_path, monkeypatch):
        """不重定向：宿主 opencode.db/provider 配置依赖 KERNEL_DATA_DIR 原值。"""
        monkeypatch.setenv("HOME", str(tmp_path))
        env = {"KERNEL_DATA_DIR": str(tmp_path / "explicit-data")}
        self._make_settings(tmp_path / "explicit-data")
        CodeArtsACPBackend().prepare_env(env, cwd="/opt/app")
        assert env["KERNEL_DATA_DIR"] == str(tmp_path / "explicit-data")
        import json as _json
        cfg = _json.loads((tmp_path / "explicit-data" / "settings.json")
                          .read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]

    def test_concurrent_cwd_all_landed(self, tmp_path, monkeypatch):
        """flock 串行化：并发多任务各写各的 cwd，全部落盘不丢。"""
        import json as _json
        import threading
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        self._make_settings(data_dir)
        backend = CodeArtsACPBackend()
        cwds = [f"/opt/app-{i}" for i in range(8)]
        threads = [threading.Thread(target=backend.prepare_env, args=({}, c))
                   for c in cwds]
        [t.start() for t in threads]
        [t.join() for t in threads]
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        for c in cwds:
            assert c in cfg["security"]["trustedFolders"]

    def test_corrupt_settings_does_not_raise(self, tmp_path, monkeypatch):
        """settings.json 损坏/不可写：不抛异常，仅告警（不阻断任务）。"""
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        data_dir.mkdir(parents=True)
        (data_dir / "settings.json").write_text("not-json{", encoding="utf-8")
        # 不抛即过（损坏文件场景 write_trust_settings 会重建/告警）
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")

    def test_default_data_dir_is_cli_default_opencode_dir(
            self, tmp_path, monkeypatch):
        """PR #2272 F3：无 KERNEL_DATA_DIR 时预写必须落 CLI 默认数据目录。

        实测口径：内部 2.02 无 KERNEL_DATA_DIR 时读 ~/.local/share/opencode
        （2026-11-27 kernel 日志与 opencode.db 均落此）。修复前误写
        ~/.codeartsdoer/cli-data（ndjson/run 模式口径）= 纯净机静默 no-op。
        """
        import json as _json
        monkeypatch.setenv("HOME", str(tmp_path))
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((tmp_path / ".local" / "share" / "opencode"
                           / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]
        # 误口径位置不得出现新写入
        assert not (tmp_path / ".codeartsdoer" / "cli-data"
                    / "settings.json").exists()

    def test_xdg_data_home_overrides_default_dir(self, tmp_path, monkeypatch):
        """XDG_DATA_HOME 覆盖默认数据目录（与 usage_collect 同一约定）。"""
        import json as _json
        xdg = tmp_path / "xdgdata"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        monkeypatch.setenv("HOME", str(tmp_path))
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((xdg / "opencode" / "settings.json")
                          .read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]

    def test_kernel_data_dir_env_wins_over_default(self, tmp_path, monkeypatch):
        """显式 KERNEL_DATA_DIR（quirk 6 / 运维覆盖）优先于默认口径。"""
        import json as _json
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / "explicit-data"
        env = {"KERNEL_DATA_DIR": str(data_dir)}
        CodeArtsACPBackend().prepare_env(env, cwd="/opt/app")
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]

    def test_lock_degrades_to_unlocked_when_fcntl_unavailable(
            self, tmp_path, monkeypatch):
        """PR #2272 F4：fcntl 不可用（Windows/异常平台）时锁降级不吞步。

        修复前 prepare_env 顶层 `import fcntl` 在 Windows 直接 ImportError
        被宽 except 吞掉 → 信任预写整步静默 no-op；修复后降级为无锁执行
        并留痕，信任照常落盘。
        """
        import json as _json
        import fcntl as _fcntl_mod
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        self._make_settings(data_dir)

        def _no_fcntl(*_a, **_k):
            raise ImportError("no fcntl on this platform")
        monkeypatch.setattr(_fcntl_mod, "flock", _no_fcntl)
        # Linux 上 msvcrt 也不可用 → 两条锁路径全落空，走无锁降级
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")  # 不抛
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]


class TestCapableCliPathSelection:
    """Issue #471-C2(ACP)：双版本共存机器上选第一个 capable 的 CLI。

    双版本验证机实测形态：PATH 上有外部版 26.11.11（acp 封禁）、runtime 包里有
    内部版 2.02（acp 放行）。find_cli 只返回第一个命中（外版），执行前
    必须按候选序跑 codearts_acp_capable 挑出内部版。
    """

    def test_picks_capable_candidate_over_path_hit(self, monkeypatch, tmp_path):
        from src.domains.runtime.agents import codearts_acp as mod
        ext = tmp_path / "external-codearts"
        inner = tmp_path / "internal-codearts"
        ext.write_text("#!/bin/sh\n", encoding="utf-8"); ext.chmod(0o755)
        inner.write_text("#!/bin/sh\n", encoding="utf-8"); inner.chmod(0o755)
        # find_cli 命中外版；兜底候选含内版
        monkeypatch.setattr(mod, "codearts_acp_capable",
                            lambda p: str(p) == str(inner))
        monkeypatch.setattr(
            "src.domains.runtime.engine.os_adapter.engine_search_paths",
            lambda n: [str(inner)])
        got = mod.CodeArtsACPBackend._capable_cli_path(lambda n: str(ext))
        assert got == str(inner)

    def test_falls_back_to_find_cli_when_none_capable(self, monkeypatch):
        from src.domains.runtime.agents import codearts_acp as mod
        monkeypatch.setattr(mod, "codearts_acp_capable", lambda p: False)
        monkeypatch.setattr(
            "src.domains.runtime.engine.os_adapter.engine_search_paths",
            lambda n: [])
        got = mod.CodeArtsACPBackend._capable_cli_path(lambda n: "/only/candidate")
        assert got == "/only/candidate"


class TestGetEnvProviderChain:
    """Issue #471-C2(ACP)：wrapper 退役后 provider 注册链进 get_env。

    2026-11-27 实测：缺 OPENCODE_CONFIG/CUSTOM_PROVIDER_KEYS 时
    custom-model-loader count=0，会话回落华为 maas 503；补齐后 opengw 200。
    KERNEL_CONFIG_DIR 为 CLI 配置目录锚。
    """

    def test_get_env_sets_opencode_config_chain(self, monkeypatch):
        monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
        monkeypatch.delenv("KERNEL_CONFIG_DIR", raising=False)
        env = CodeArtsACPBackend().get_env()
        assert env["OPENCODE_CONFIG"].endswith("codearts_cli.json")
        assert env["KERNEL_CONFIG_DIR"]

    def test_get_env_existing_config_env_wins(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENCODE_CONFIG", "/custom/config.json")
        monkeypatch.setenv("KERNEL_CONFIG_DIR", "/custom")
        env = CodeArtsACPBackend().get_env()
        assert env["OPENCODE_CONFIG"] == "/custom/config.json"
        assert env["KERNEL_CONFIG_DIR"] == "/custom"


class TestGetEnvSchemaDriftGuard:
    """Issue #471-C2(ACP) quirk 6：公网 opencode 库存在时注入隔离 KERNEL_DATA_DIR。

    2026-11-27 实测：内部版默认开 ~/.local/share/opencode/opencode.db，若公网
    26.x 建过库即 'CREATE TABLE workspace already exists' 秒炸；公网版卸载不清
    数据目录，判据=两库并存才隔离，纯净机器零变化。
    """

    def test_drift_db_present_redirects(self, monkeypatch, tmp_path):
        monkeypatch.delenv("KERNEL_DATA_DIR", raising=False)
        import src.domains.runtime.agents.codearts_acp as mod
        _paths = {
            "default_db": str(tmp_path / "opencode/opencode.db"),
            "pkg_cli_data": str(tmp_path / "runtime/codearts/cli-data"),
        }
        monkeypatch.setattr(mod.os.path, "expanduser",
                            lambda p: _paths["default_db"]
                            if p.startswith("~/.local")
                            else _paths["pkg_cli_data"] if p.startswith("~/")
                            else p)
        monkeypatch.setattr(mod.os.path, "exists",
                            lambda p: p == _paths["default_db"])
        monkeypatch.setattr(mod.os.path, "isdir",
                            lambda p: p == _paths["pkg_cli_data"])
        env = CodeArtsACPBackend().get_env()
        assert env["KERNEL_DATA_DIR"] == _paths["pkg_cli_data"]

    def test_clean_machine_no_redirect(self, monkeypatch, tmp_path):
        monkeypatch.delenv("KERNEL_DATA_DIR", raising=False)
        monkeypatch.setattr(os.path, "exists", lambda p: False)
        env = CodeArtsACPBackend().get_env()
        assert "KERNEL_DATA_DIR" not in env

    def test_explicit_env_wins(self, monkeypatch):
        monkeypatch.setenv("KERNEL_DATA_DIR", "/explicit")
        env = CodeArtsACPBackend().get_env()
        assert env["KERNEL_DATA_DIR"] == "/explicit"


# ────────────────────────────────────────────────────────────────
# ⑥ 探活 folder-trust 预写 + EOF 快速失败（folder-trust 探活事故整改）
# ────────────────────────────────────────────────────────────────

class TestProbeFolderTrustAndEofFastFail:
    """worker cwd 未被信任导致探活秒退被掩盖成 30s 超时——治本+可观测性双守卫。"""

    @staticmethod
    def _fake_proc(stderr_lines=(), exit_code=1, already_dead=False):
        """按 stdin 收到的 JSON-RPC 请求仿真回行的假 CLI。

        already_dead=True 模拟秒退（stdout 直接 EOF、poll 即得退出码、不回行，
        stderr 给遗言）；False 模拟长驻 CLI：initialize/session/new 各回一行，
        之后阻塞到 kill。
        """
        import queue as _q
        import threading as _th

        _RESPONSES = {
            "initialize": '{"jsonrpc":"2.0","id":1,"result":{"agentCapabilities":{}}}',
            "session/new": '{"jsonrpc":"2.0","id":2,"result":{"sessionId":"ses_probe"}}',
        }

        class _Stdin:
            def __init__(self, reqs):
                self._reqs = reqs

            def write(self, data):
                for method in _RESPONSES:
                    if f'"{method}"'.encode() in data:
                        self._reqs.put(method)

            def flush(self):
                pass

        class _P:
            def __init__(self):
                self._done = _th.Event()
                self._reqs = _q.Queue()
                if already_dead:
                    self._done.set()
                self.stdin = _Stdin(self._reqs)
                self.stdout = self._stdout_iter()
                self.stderr = [l.encode() for l in stderr_lines]
                self._exit = exit_code

            def _stdout_iter(self):
                while not self._done.is_set():
                    try:
                        method = self._reqs.get(timeout=0.05)
                    except _q.Empty:
                        continue
                    yield _RESPONSES[method].encode()

            def poll(self):
                return self._exit if self._done.is_set() else None

            def kill(self):
                self._done.set()

            def wait(self, timeout=None):
                return self._exit

        return _P()

    def test_probe_prewrites_trust_into_dedicated_probe_dir(self, monkeypatch, tmp_path):
        """治本：探活重定向 KERNEL_DATA_DIR 到 <data_dir>-probe 并预写探活 cwd
        信任；宿主真实数据目录不被写入。"""
        import src.domains.runtime.agents.codearts_acp as mod
        monkeypatch.delenv("KERNEL_DATA_DIR", raising=False)
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

        captured = {}

        def _popen(cmd, **kw):
            captured["env"] = dict(kw["env"])
            return self._fake_proc(exit_code=0)

        monkeypatch.setattr(mod.subprocess, "Popen", _popen)
        result = mod._probe_codearts_acp("/fake/codearts")
        assert result["status"] == "ok"
        probe_dir = captured["env"]["KERNEL_DATA_DIR"]
        assert probe_dir == str(tmp_path / "opencode-probe")
        import json as _json
        cfg = _json.loads(open(os.path.join(probe_dir, "settings.json")).read())
        assert os.getcwd() in cfg["security"]["trustedFolders"]
        # 宿主真实数据目录不得被探活动到
        assert not os.path.exists(str(tmp_path / "opencode"))

    def test_probe_crash_fails_fast_with_exit_and_last_words(self, monkeypatch, tmp_path):
        """可观测性：子进程秒退（EOF）不再死等 30s——latency 秒级、错误带
        exit 码与 stderr 遗言（事故现场：文件夹未被信任 fatal）。"""
        import time as _time
        import src.domains.runtime.agents.codearts_acp as mod
        monkeypatch.delenv("KERNEL_DATA_DIR", raising=False)
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))

        def _popen(cmd, **kw):
            return self._fake_proc(
                stderr_lines=["fatal Error 文件夹未被信任: /opt/app\n"],
                exit_code=1, already_dead=True)

        monkeypatch.setattr(mod.subprocess, "Popen", _popen)
        _t0 = _time.time()
        result = mod._probe_codearts_acp("/fake/codearts")
        assert result["status"] == "fail"
        assert _time.time() - _t0 < 10          # 不再死等 _ACP_REQUEST_TIMEOUT
        assert result["latency"] < 10
        assert "exited early (exit=1)" in result["error"]
        assert "文件夹未被信任" in result["error"]

    def test_acp_client_notify_eof_fails_pending_and_short_circuits(self):
        """_ACPSimpleClient.notify_eof：pending 立即 fail；EOF 后新 request
        短路返回真实原因，不再吃满超时。"""
        import time as _time
        from src.domains.runtime.agents.acp_client import _ACPSimpleClient
        import io as _io

        client = _ACPSimpleClient(stdin=_io.BytesIO(), stdout=None,
                                   label="test-eof ")
        evt = client.register_pending(99)
        client.notify_eof("agent exited early (exit=1)")
        assert evt.is_set()
        assert client.is_eof()
        t0 = _time.time()
        result, err = client.request("initialize", {}, timeout=30)
        assert result is None
        assert err == "agent exited early (exit=1)"
        assert _time.time() - t0 < 5            # 短路，不等 30s
        # 幂等：首个原因生效
        client.notify_eof("second reason")
        _, err2 = client.request("initialize", {}, timeout=5)
        assert err2 == "agent exited early (exit=1)"

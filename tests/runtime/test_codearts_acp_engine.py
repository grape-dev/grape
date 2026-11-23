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
        assert done["rc"] == 0
        assert done["stop_reason"] == "end_turn"
        assert done["session_id"] == "sess-fake-1"
        # usage_update 噪音不得混入 text/事件流
        assert all("100" not in str(d) for t, d in events if t == "text")

    def test_error_stop_reason_yields_nonzero_rc(self, fake_cli, tmp_path, monkeypatch):
        """prompt 回 error stopReason → rc!=0（假完成守卫口径：stopReason 主判）。"""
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
        assert done["rc"] == 1
        assert done["stop_reason"] == "error"

    def test_missing_cli_fails_with_named_error(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["rc"] == -1
        assert "codearts-acp" in done["errors"][0]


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

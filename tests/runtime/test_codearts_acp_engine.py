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



def _make_fake_cli(tmp_path, body: str) -> str:
    cli = tmp_path / "codearts"
    cli.write_text(textwrap.dedent(body), encoding="utf-8")
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
    return str(cli)


class TestCapabilityGate:

    def test_public_26x_blocked_acp_is_not_capable(self, tmp_path):
        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            echo "The 'acp' command is not supported."
            exit 1
            """)
        assert codearts_acp_capable(cli) is False

    def test_internal_2x_acp_help_is_capable(self, tmp_path):
        cli = _make_fake_cli(tmp_path, """\
            #!/bin/sh
            echo "codearts acp    start ACP (Agent Client Protocol) server"
            exit 0
            """)
        assert codearts_acp_capable(cli) is True

    def test_missing_cli_is_not_capable(self, tmp_path):
        assert codearts_acp_capable(str(tmp_path / "nonexistent")) is False



class TestGetEnvGates:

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
        monkeypatch.delenv("PLUGIN_ENV", raising=False)
        monkeypatch.delenv("OPENCODE_MODE", raising=False)
        env = CodeArtsACPBackend().get_env()
        assert env["PLUGIN_ENV"] == "hc"
        assert env["OPENCODE_MODE"] == "tui"

    def test_get_env_existing_interceptor_env_not_overwritten(self, monkeypatch):
        monkeypatch.setenv("PLUGIN_ENV", "custom")
        monkeypatch.setenv("OPENCODE_MODE", "cli")
        env = CodeArtsACPBackend().get_env()
        assert env["PLUGIN_ENV"] == "custom"
        assert env["OPENCODE_MODE"] == "cli"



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
        assert done["exit_code"] == 0
        assert done["oc_session_id"] == "sess-fake-1"
        assert done["stop_reason"] == "end_turn"
        assert done["session_id"] == "sess-fake-1"
        assert done["rc"] == done["exit_code"]
        assert all("100" not in str(d) for t, d in events if t == "text")

    def test_error_stop_reason_yields_nonzero_rc(self, fake_cli, tmp_path, monkeypatch):
        script = fake_cli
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
        with open(fake_cli, encoding="utf-8") as f:
            body = f.read()
        body = body.replace(
            '"result": {\n            "stopReason": "end_turn",\n            "usage": {"totalTokens": 11198},\n        }})',
            '"error": {"code": -32000, "message": "provider opengw/glm-5.3 not registered"}})')
        assert '"stopReason": "end_turn"' not in body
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
        events = self._collect(
            CodeArtsACPBackend().stream_execute(
                prompt="hi", cwd=str(tmp_path), max_exec_seconds=30))
        done = [d for t, d in events if t == "done"][0]
        assert done["exit_code"] == 0
        assert done["text"] == "chunk-1 chunk-2"
        assert done["errors"] == []

    def test_thinking_only_turn_falls_back_to_thinking_text(self, fake_cli, tmp_path):
        with open(fake_cli, encoding="utf-8") as f:
            body = f.read()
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
        assert done["text"] == f"thinking:{os.linesep}{os.linesep}think-1 think-2"
        assert done["errors"] == []
        thinking_events = [d for t, d in events if t == "thinking"]
        assert thinking_events == ["think-1 ", "think-2"]
        assert not [d for t, d in events if t == "text"]

    def test_mixed_text_and_thinking_prefers_text(self, fake_cli, tmp_path):
        with open(fake_cli, encoding="utf-8") as f:
            body = f.read()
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
        assert done["text"] == "chunk-1 chunk-2"
        assert "think-x" not in done["text"]
        assert [d for t, d in events if t == "thinking"] == ["think-x"]

    def test_missing_cli_fails_with_named_error(self, tmp_path, monkeypatch):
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
        script = fake_cli
        with open(script, encoding="utf-8") as f:
            body = f.read()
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
        script = fake_cli
        with open(script, encoding="utf-8") as f:
            body = f.read()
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
        import time as _time
        script = fake_cli
        with open(script, encoding="utf-8") as f:
            body = f.read()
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
        assert elapsed < 10
        assert done["exit_code"] == -1
        assert done["rc"] == -1
        assert "exited early" in done["errors"][0]
        assert "exit=3" in done["errors"][0]
        assert "boom: agent crashed" in done["stderr"]



class TestWiring:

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
        from src.domains.runtime.agents.executor import get_backend
        backend = get_backend("codearts-acp")
        assert callable(getattr(backend, "acp_backend", None))


class TestB2ConstantsGate:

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
        from src.domains.runtime.agents.codearts_acp import (
            _ACP_REQUEST_TIMEOUT, _PROC_KILL_WAIT, _EVENT_PUMP_INTERVAL,
        )
        assert _ACP_REQUEST_TIMEOUT == 30.0
        assert _PROC_KILL_WAIT == 5.0
        assert _EVENT_PUMP_INTERVAL == 0.05



class TestDiscoverRejectGate:

    def _discover(self, monkeypatch, candidates, capable):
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
        inner = str(tmp_path / "internal-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [inner], capable=[inner])
        assert codearts["installed"] is False
        assert codearts_acp["installed"] is True
        assert codearts_acp["cli_path"] == inner

    def test_public_26x_only_registers_ndjson_row(self, monkeypatch, tmp_path):
        pub = str(tmp_path / "public-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [pub], capable=[])
        assert codearts["installed"] is True
        assert codearts_acp["installed"] is False

    def test_dual_version_acp_row_wins_internal_path(
            self, monkeypatch, tmp_path):
        pub = str(tmp_path / "public-codearts")
        inner = str(tmp_path / "internal-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [pub, inner], capable=[inner])
        assert codearts_acp["installed"] is True
        assert codearts_acp["cli_path"] == inner
        assert codearts["installed"] is False

    def test_dual_version_public_only_capable_keeps_ndjson(
            self, monkeypatch, tmp_path):
        pub = str(tmp_path / "public-codearts")
        inner = str(tmp_path / "another-public-codearts")
        codearts, codearts_acp = self._discover(
            monkeypatch, [pub, inner], capable=[])
        assert codearts["installed"] is True
        assert codearts_acp["installed"] is False

    def test_reject_capability_wired_in_descriptor(self):
        from src.domains.runtime.engine.descriptor import get_registry
        dm = get_registry().discover_map()
        assert dm["codearts"].get("reject_capability") == "codearts_acp"



class TestQaRound2Fixes:

    def test_probe_spawn_failure_maps_to_spawn_failed_status(self, monkeypatch):
        import errno
        from src.domains.runtime.agents import codearts_acp

        def _boom(*a, **kw):
            raise OSError(errno.EMFILE, "Too many open files")
        monkeypatch.setattr(codearts_acp.subprocess, "Popen", _boom)
        result = codearts_acp._probe_codearts_acp("/fake/codearts")
        assert result["status"] == "spawn_failed"
        assert "EMFILE" in result["error"] or "Too many open files" in result["error"]

    def test_probe_generic_failure_stays_fail(self, monkeypatch):
        from src.domains.runtime.agents import codearts_acp

        def _boom(*a, **kw):
            raise RuntimeError("boom")
        monkeypatch.setattr(codearts_acp.subprocess, "Popen", _boom)
        result = codearts_acp._probe_codearts_acp("/fake/codearts")
        assert result["status"] == "fail"

    def test_capable_negative_result_cached(self, tmp_path, monkeypatch):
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
        assert len(calls) == 1
        assert cli in codearts_acp.codearts_acp_capable._cache

    def test_capable_false_logs_warning_once(self, tmp_path, monkeypatch, caplog):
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
        assert len(warns) == 1

    def test_capable_timeout_is_env_tunable(self, tmp_path, monkeypatch):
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
        hit = codearts_acp.codearts_acp_capable._cache[cli]
        assert hit[2] <= 600.0


class TestPrepareEnvFolderTrust:

    @pytest.fixture(autouse=True)
    def _isolate_xdg(self, monkeypatch):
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
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        data_dir.mkdir(parents=True)
        (data_dir / "settings.json").write_text("not-json{", encoding="utf-8")
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")

    def test_default_data_dir_is_cli_default_opencode_dir(
            self, tmp_path, monkeypatch):
        import json as _json
        monkeypatch.setenv("HOME", str(tmp_path))
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((tmp_path / ".local" / "share" / "opencode"
                           / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]
        assert not (tmp_path / ".codeartsdoer" / "cli-data"
                    / "settings.json").exists()

    def test_xdg_data_home_overrides_default_dir(self, tmp_path, monkeypatch):
        import json as _json
        xdg = tmp_path / "xdgdata"
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        monkeypatch.setenv("HOME", str(tmp_path))
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((xdg / "opencode" / "settings.json")
                          .read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]

    def test_kernel_data_dir_env_wins_over_default(self, tmp_path, monkeypatch):
        import json as _json
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / "explicit-data"
        env = {"KERNEL_DATA_DIR": str(data_dir)}
        CodeArtsACPBackend().prepare_env(env, cwd="/opt/app")
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]

    def test_lock_degrades_to_unlocked_when_fcntl_unavailable(
            self, tmp_path, monkeypatch):
        import json as _json
        import fcntl as _fcntl_mod
        monkeypatch.setenv("HOME", str(tmp_path))
        data_dir = tmp_path / ".local" / "share" / "opencode"
        self._make_settings(data_dir)

        def _no_fcntl(*_a, **_k):
            raise ImportError("no fcntl on this platform")
        monkeypatch.setattr(_fcntl_mod, "flock", _no_fcntl)
        CodeArtsACPBackend().prepare_env({}, cwd="/opt/app")
        cfg = _json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
        assert "/opt/app" in cfg["security"]["trustedFolders"]


class TestCapableCliPathSelection:

    def test_picks_capable_candidate_over_path_hit(self, monkeypatch, tmp_path):
        from src.domains.runtime.agents import codearts_acp as mod
        ext = tmp_path / "external-codearts"
        inner = tmp_path / "internal-codearts"
        ext.write_text("#!/bin/sh\n", encoding="utf-8"); ext.chmod(0o755)
        inner.write_text("#!/bin/sh\n", encoding="utf-8"); inner.chmod(0o755)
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



class TestProbeFolderTrustAndEofFastFail:

    @staticmethod
    def _fake_proc(stderr_lines=(), exit_code=1, already_dead=False):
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
        assert not os.path.exists(str(tmp_path / "opencode"))

    def test_probe_crash_fails_fast_with_exit_and_last_words(self, monkeypatch, tmp_path):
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
        assert _time.time() - _t0 < 10
        assert result["latency"] < 10
        assert "exited early (exit=1)" in result["error"]
        assert "文件夹未被信任" in result["error"]

    def test_acp_client_notify_eof_fails_pending_and_short_circuits(self):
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
        assert _time.time() - t0 < 5
        client.notify_eof("second reason")
        _, err2 = client.request("initialize", {}, timeout=5)
        assert err2 == "agent exited early (exit=1)"

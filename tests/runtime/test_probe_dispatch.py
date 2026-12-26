import pytest



class TestDescriptorProbeFields:
    def test_all_acp_handshake_have_impl(self):
        from src.domains.runtime.engine.descriptor import get_registry
        for name, d in get_registry().all().items():
            if d["probe"]["mode"] == "acp_handshake":
                impl = d["probe"].get("impl")
                assert impl, f"{name}: probe.mode=acp_handshake 但缺 probe.impl"

    def test_impl_tokens_registered(self):
        from src.domains.runtime.engine.descriptor import get_registry
        from src.domains.runtime.engine.probe_dispatch import _ACP_IMPLS
        for name, d in get_registry().all().items():
            impl = d["probe"].get("impl")
            if impl:
                assert impl in _ACP_IMPLS, f"{name}: probe.impl={impl!r} 未注册"



class TestProbeLight:
    def test_hermes_light_args_from_descriptor(self):
        from src.domains.runtime.engine.descriptor import get_registry
        assert get_registry().light_probe_args("hermes") == ["acp", "--check"]

    def test_default_light_args(self):
        from src.domains.runtime.engine.descriptor import get_registry
        assert get_registry().light_probe_args("opencode") == ["--version"]

    def test_local_probe_no_manual_hermes_override(self):
        import inspect
        from src.domains.runtime.engine import local_probe
        src = inspect.getsource(local_probe.probe_local_engines)
        assert '"hermes"' not in src, "probe_local_engines 不得再按名字手抄覆盖（合一散点）"
        assert 'probe_args": ' not in src and "probe_args\":" not in src, \
            "probe_local_engines 不得再注入手抄 probe_args"
        src_one = inspect.getsource(local_probe._probe_one)
        assert "light_probe_args" in src_one, "_probe_one 应从 descriptor 取浅探参数"



class TestProbeDeep:
    def test_unknown_engine_skip(self):
        from src.domains.runtime.engine.probe_dispatch import probe_deep
        r = probe_deep("no-such-engine")
        assert r["status"] == "skip"
        assert "unknown engine" in r["error"]

    def test_acp_handshake_dispatches_by_impl(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        import src.domains.runtime.engine.agent as agent_mod
        for token, (mod_name, fn_name) in probe_dispatch._ACP_IMPLS.items():
            mod = __import__(mod_name, fromlist=[fn_name])
            assert callable(getattr(mod, fn_name)), f"impl {token} 符号不存在"
        assert probe_dispatch._ACP_IMPLS["hwcloud_acp"] == (
            "src.domains.runtime.engine.agent", "_probe_hwcloud_acp")
        monkeypatch.setitem(
            probe_dispatch._ACP_IMPLS, "hwcloud_acp",
            ("tests.runtime.test_probe_dispatch", "_fake_acp_impl"),
        )
        r = probe_dispatch.probe_deep("hwcloud", cli_path="/bin/true")
        assert r == {"status": "ok", "via": "impl"}

    def test_cli_run_builds_command_from_descriptor(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        ran = []

        class _FakeResult:
            returncode = 0
            stdout = "hello-ok"
            stderr = ""

        def _fake_run(cmd, **kw):
            ran.append(cmd)
            return _FakeResult()

        monkeypatch.setattr(probe_dispatch.subprocess, "run", _fake_run)
        r = probe_dispatch.probe_deep("codex", cli_path="/usr/local/bin/codex")
        assert r["status"] == "ok"
        assert len(ran) == 1
        assert ran[0][0] == "/usr/local/bin/codex"
        assert "--json" in ran[0]

    def test_cursor_probe_uses_status_without_file_args(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        from src.domains.runtime.engine.descriptor import get_registry
        probe = get_registry().get("cursor")["probe"]
        assert probe["command"] == ["cursor", "--status"]
        assert probe["expect_stdout_contains"] == "Version:"
        ran = []

        class _FakeResult:
            returncode = 0
            stdout = "Version: Cursor 3.35.11\nOS Version: Windows"
            stderr = ""

        def _fake_run(cmd, **kw):
            ran.append(cmd)
            return _FakeResult()

        monkeypatch.setattr(probe_dispatch.subprocess, "run", _fake_run)
        r = probe_dispatch.probe_deep("cursor", cli_path="/usr/local/bin/cursor")
        assert r["status"] == "ok"
        assert r["output"].startswith("Version: Cursor")
        assert ran == [["/usr/local/bin/cursor", "--status"]]

    def test_cursor_probe_fails_when_cursor_not_running(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch

        class _FakeResult:
            returncode = 0
            stdout = "\n警告: --status 参数只能在已运行 Grok Build 时使用。请在启动 Grok Build 后再次运行它。\n"
            stderr = ""

        monkeypatch.setattr(
            probe_dispatch.subprocess, "run", lambda cmd, **kw: _FakeResult(),
        )
        r = probe_dispatch.probe_deep("cursor", cli_path="/usr/local/bin/cursor")
        assert r["status"] == "fail"
        assert r["reason"] == "startup"
        assert "--status 参数只能在已运行" in r["error"]

    def test_expect_stdout_contains_trims_whitespace(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        from src.domains.runtime.engine.descriptor import get_registry
        probe = get_registry().get("cursor")["probe"]
        monkeypatch.setitem(probe, "expect_stdout_contains", "  Version:  ")

        class _FakeResult:
            returncode = 0
            stdout = "Version: Cursor 3.35.11\nOS Version: Windows"
            stderr = ""

        monkeypatch.setattr(
            probe_dispatch.subprocess, "run", lambda cmd, **kw: _FakeResult(),
        )
        r = probe_dispatch.probe_deep("cursor", cli_path="/usr/local/bin/cursor")
        assert r["status"] == "ok"
        assert r["output"].startswith("Version: Cursor")

    def test_expect_stdout_contains_rejects_empty_value(self, tmp_path):
        import copy
        import json
        from src.domains.runtime.engine.descriptor import (
            EngineDescriptorRegistry, get_registry,
        )
        d = copy.deepcopy(get_registry().get("cursor"))
        for value in ("", "   "):
            d["probe"]["expect_stdout_contains"] = value
            (tmp_path / "cursor.json").write_text(json.dumps(d), encoding="utf-8")
            reg = EngineDescriptorRegistry(str(tmp_path))
            assert "cursor" not in reg
            assert "expect_stdout_contains" in reg.invalid["cursor"]

    def test_codearts_env_hook_applied(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get("codearts")
        assert d["probe"].get("env_hook") == "codearts_probe_env", \
            "codearts descriptor 应声明 probe.env_hook（folder-trust 数据目录 quirk）"



class TestConsumersDelegate:
    def test_worker_probe_engine_worker_delegates(self, monkeypatch):
        from src.domains.runtime.engine import agent, probe_dispatch
        called = []

        def _fake(name, cli_path=""):
            called.append((name, cli_path))
            return {"status": "skip", "latency": 0, "error": ""}

        monkeypatch.setattr(probe_dispatch, "probe_deep", _fake)
        agent._probe_engine_worker("hermes", "/opt/hermes")
        agent._probe_engine_worker("opencode", "/opt/oc")
        assert called == [("hermes", "/opt/hermes"), ("opencode", "/opt/oc")]
        import inspect
        src = inspect.getsource(agent._probe_engine_worker)
        for name in ("hermes", "hwcloud", "aishell"):
            assert f'== "{name}"' not in src, "worker 探活不得残留名字分支"

    def test_insight_probe_engine_delegates(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        from src.domains.insight.observability import engine_probe
        called = []

        def _fake(name, cli_path=""):
            called.append((name, cli_path))
            return {"status": "skip", "latency": 0, "error": ""}

        monkeypatch.setattr(probe_dispatch, "probe_deep", _fake)
        engine_probe._probe_engine("hwcloud", "/opt/hwc")
        engine_probe._probe_engine("codex", "/opt/codex")
        assert called == [("hwcloud", "/opt/hwc"), ("codex", "/opt/codex")]
        import inspect
        src = inspect.getsource(engine_probe._probe_engine)
        for name in ("hermes", "aishell"):
            assert f'== "{name}"' not in src, "insight 探活不得残留名字分支"

    def test_insight_local_hermes_acp_copy_removed(self):
        from src.domains.insight.observability import engine_probe
        assert not hasattr(engine_probe, "_probe_hermes_acp"), \
            "insight 侧 hermes 探活副本应删（aishell 单源先例：import agent 实现）"


def _fake_acp_impl(cli_path):
    return {"status": "ok", "via": "impl"}



class TestSpawnFailedThreeState:

    def _probe_with_run_raising(self, monkeypatch, exc):
        from src.domains.runtime.engine import probe_dispatch

        def _raise(cmd, **kw):
            raise exc

        monkeypatch.setattr(probe_dispatch.subprocess, "run", _raise)
        return probe_dispatch.probe_deep("codex", cli_path="/usr/local/bin/codex")

    def test_spawn_failure_status(self, monkeypatch):
        import errno
        r = self._probe_with_run_raising(
            monkeypatch, OSError(errno.EMFILE, "too many open files"))
        assert r["status"] == "spawn_failed", r
        assert "spawn failed" in r["error"]

    def test_non_spawn_os_failure_stays_fail(self, monkeypatch):
        r = self._probe_with_run_raising(monkeypatch, OSError("boom"))
        assert r["status"] == "fail", r

    def test_consumer_gate_uses_spawn_failed(self):
        import inspect
        from src.domains.runtime.engine import service
        src = inspect.getsource(service)
        assert "spawn_failed" in src, \
            "engine service 须消费 spawn_failed 态（认领闸门拦截派单）"


class TestProbeErrorTwoStreamTail:

    def _probe_fail(self, monkeypatch, stderr, stdout):
        from src.domains.runtime.engine import probe_dispatch

        class _Res:
            returncode = 1
            stderr = ""
            stdout = ""

        res = _Res()
        res.stderr, res.stdout = stderr, stdout
        monkeypatch.setattr(probe_dispatch.subprocess, "run", lambda cmd, **kw: res)
        return probe_dispatch.probe_deep("codex", cli_path="/usr/local/bin/codex")

    def test_stderr_root_cause_survives_long_stdout(self, monkeypatch):
        r = self._probe_fail(
            monkeypatch,
            stderr="[error] Missing environment variable: OPENAI_API_KEY",
            stdout="reading additional input from stdin... " * 40,
        )
        assert r["status"] == "fail"
        assert "Missing environment variable: OPENAI_API_KEY" in r["error"], r["error"]

    def test_stdout_root_cause_kept_when_stderr_is_progress_only(self, monkeypatch):
        r = self._probe_fail(
            monkeypatch,
            stderr="Reading additional input from stdin...",
            stdout="x" * 600 + '{"error":"model not in allowlist"}',
        )
        assert r["status"] == "fail"
        assert "model not in allowlist" in r["error"], r["error"]


class TestAtomcodeArgsHook:

    def _probe_with_help(self, monkeypatch, help_text):
        from src.domains.runtime.engine import probe_dispatch
        seen = {}

        class _Res:
            returncode = 0
            stdout = "OK"
            stderr = ""

        class _HelpRes:
            returncode = 0
            stdout = help_text
            stderr = ""

        def _fake_run(cmd, **kw):
            if "--help" in cmd:
                return _HelpRes()
            seen["cmd"] = list(cmd)
            return _Res()

        monkeypatch.setattr(probe_dispatch.subprocess, "run", _fake_run)
        r = probe_dispatch.probe_deep("atomcode", cli_path="atomcode")
        return r, seen.get("cmd")

    def test_flags_appended_when_supported(self, monkeypatch):
        r, cmd = self._probe_with_help(monkeypatch, "--ephemeral --no-tools")
        assert r["status"] == "ok"
        assert "--ephemeral" in cmd and "--no-tools" in cmd, cmd

    def test_flags_omitted_when_unsupported(self, monkeypatch):
        r, cmd = self._probe_with_help(monkeypatch, "--prompt-file <PATH>")
        assert r["status"] == "ok"
        assert "--ephemeral" not in cmd and "--no-tools" not in cmd, cmd

    def test_help_probe_unavailable_keeps_base_args(self, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch

        def _raise(cmd, **kw):
            if "--help" in cmd:
                raise FileNotFoundError("no cli")
            return type("_R", (), {"returncode": 0, "stdout": "OK", "stderr": ""})()

        monkeypatch.setattr(probe_dispatch.subprocess, "run", _raise)
        r = probe_dispatch.probe_deep("atomcode", cli_path="atomcode")
        assert r["status"] == "ok"

    def test_descriptor_declares_args_hook(self):
        from src.domains.runtime.engine.descriptor import get_registry
        d = get_registry().get("atomcode")
        assert d["probe"].get("args_hook") == "atomcode_help_flags"
        assert d["probe"]["command"] == ["atomcode", "-p", "Reply OK"], \
            "版本相关可选开关不得固化进 probe.command"
        assert set(d["probe"].get("optional_flags", [])) == {"--no-tools", "--ephemeral"}


class TestProbeSubprocessUtf8Decode:

    @staticmethod
    def _write_script(tmp_path, name, body):
        import os
        p = tmp_path / name
        p.write_text("#! /usr/bin/env python3\n" + body, encoding="utf-8")
        os.chmod(p, 0o755)
        return str(p)

    def test_non_utf8_warning_keeps_error_text(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        script = self._write_script(
            tmp_path, "cursor-warn",
            "import sys\n"
            "sys.stdout.buffer.write("
            "b'\\xbe\\xaf\\xb8\\xe6 Warning: Cursor not running\\n')\n",
        )
        r = probe_dispatch.probe_deep("cursor", cli_path=script)
        assert r["status"] == "fail"
        assert r["reason"] == "startup"
        assert r["error"].startswith("unexpected output: "), r["error"]
        assert "Warning: Cursor not running" in r["error"], r["error"]
        assert "UnicodeDecodeError" not in r["error"]

    def test_non_utf8_stderr_on_failure_keeps_error_text(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        script = self._write_script(
            tmp_path, "cursor-fail",
            "import sys\n"
            "sys.stderr.buffer.write("
            "b'\\xbe\\xaf\\xb8\\xe6 Error: token expired\\n')\n"
            "sys.exit(1)\n",
        )
        r = probe_dispatch.probe_deep("cursor", cli_path=script)
        assert r["status"] == "fail"
        assert r["error"].startswith("exit=1: "), r["error"]
        assert "Error: token expired" in r["error"], r["error"]
        assert "UnicodeDecodeError" not in r["error"]

    def test_help_probe_decodes_non_utf8_output(self, tmp_path, monkeypatch):
        from src.domains.runtime.engine import probe_dispatch
        script = self._write_script(
            tmp_path, "atomcode-help",
            "import sys\n"
            "sys.stdout.buffer.write("
            "b'\\xbe\\xaf\\xb8\\xe6 --ephemeral --no-tools\\n')\n",
        )
        cmd = probe_dispatch._append_optional_flags_by_help(
            [script, "-p", "Reply OK"], ["--ephemeral", "--no-tools"])
        assert "--ephemeral" in cmd and "--no-tools" in cmd, cmd

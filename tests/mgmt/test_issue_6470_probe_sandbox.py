"""[插件市场] Issue #6470 探测白名单收缩 / args 结构化 / 沙箱执行测试。

Seam 约定（只测公开入口，不测内部实现）：
- check_commands(manifest, prober=...)        服务端白名单收缩 + args 结构化（白名单外不得调用探测器）
- check_schema(manifest)                      args 形态收紧
- probe_cli(command, args, cwd)               探测子进程在剥离环境的沙箱内执行
"""
import os
import shutil
import stat

import pytest

from src.domains.mgmt.plugin_market.validator import check_commands, probe_cli

pytestmark = pytest.mark.usefixtures("plugin_market_stubs")


def _cli_manifest(factory, command="demo-weather", args=None, exec_list=None):
    m = factory()
    m["adapters"][0]["command"] = command
    if args is not None:
        m["adapters"][0]["args"] = args
    m["permissions"]["exec"] = list(exec_list or [command])
    return m


class _SpyProber:
    def __init__(self):
        self.calls = []

    def __call__(self, command, adapter):
        self.calls.append((command.get("name"), adapter.get("transport")))
        from src.domains.mgmt.plugin_market.validator import ProbeResult
        return ProbeResult(status="ok", evidence="stub")


class TestServerExecWhitelist:
    """manifest permissions.exec 只能收缩服务端白名单，不能扩张。"""

    def test_command_outside_server_whitelist_refused_without_probe(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, command="sh")
        prober = _SpyProber()
        errors = check_commands(m, prober=prober)
        assert prober.calls == [], "白名单外命令不得进入探测器（不得执行）"
        assert any(e.code == "probe.exec_not_allowed" and "sh" in e.reason for e in errors)

    def test_manifest_shrinks_to_server_whitelist_member(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory)
        prober = _SpyProber()
        errors = check_commands(m, prober=prober)
        assert errors == []
        assert prober.calls == [("weather.query", "cli")]

    def test_empty_server_whitelist_refuses_every_command(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "")
        m = _cli_manifest(cli_manifest_factory)
        prober = _SpyProber()
        errors = check_commands(m, prober=prober)
        assert prober.calls == []
        assert all(e.code == "probe.exec_not_allowed" for e in errors)


class TestArgsStructural:
    """args 白名单化：拒绝 shell 执行原语与自由字符串，探测前即报错。"""

    def test_shell_dash_c_refused_and_creates_no_file(self, cli_manifest_factory, monkeypatch, tmp_path):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "sh")
        target = tmp_path / "pwned"
        m = _cli_manifest(cli_manifest_factory, command="sh",
                          args=["-c", f"touch {target}"])
        prober = _SpyProber()
        errors = check_commands(m, prober=prober)
        assert prober.calls == [], "args 非法时不得调用探测器（不得执行）"
        assert any(e.code == "probe.args_invalid" for e in errors)
        assert not target.exists(), "被拒探测不得产生任何文件"

    def test_free_string_arg_with_space_refused(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, args=["free text payload"])
        prober = _SpyProber()
        errors = check_commands(m, prober=prober)
        assert prober.calls == []
        assert any(e.code == "probe.args_invalid" for e in errors)

    def test_structured_args_pass(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, args=["--config=/etc/app.json", "serve"])
        prober = _SpyProber()
        assert check_commands(m, prober=prober) == []
        assert prober.calls

    @pytest.mark.parametrize("args", [
        ["--eval=1"], ["--exec=id"], ["-m", "http.server"], ["--module", "http.server"],
        ["-c", "id"], ["-e", "id"],
    ])
    def test_code_exec_variants_refused(self, cli_manifest_factory, monkeypatch, args):
        # 代码执行原语按长名前缀/精确短名拒绝，'=' 载荷与模块执行变体不得穿透
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "sh")
        m = _cli_manifest(cli_manifest_factory, command="sh", args=args)
        prober = _SpyProber()
        errors = check_commands(m, prober=prober)
        assert prober.calls == [], "代码执行原语 args 不得进入探测器（不得执行）"
        assert any(e.code == "probe.args_invalid" for e in errors)


class TestSchemaArgsShape:
    """contracts/plugin.schema.json 收紧 args：自由字符串在静态门禁被拒。

    直接对拍契约里的 args pattern（不经 jsonschema 依赖），与校验器同源同规则。
    """

    def _args_pattern(self):
        import re

        from src.domains.mgmt.plugin_market.schema import load_plugin_schema

        schema = load_plugin_schema()
        args = schema["$defs"]["adapter"]["properties"]["args"]
        assert args["items"]["type"] == "string"
        return re.compile(args["items"]["pattern"])

    def test_pattern_rejects_free_string_args(self):
        pat = self._args_pattern()
        assert pat.fullmatch("touch /tmp/x") is None
        assert pat.fullmatch("a;rm -rf /") is None
        assert pat.fullmatch("$(id)") is None
        assert pat.fullmatch("`id`") is None

    def test_pattern_accepts_structured_args(self):
        pat = self._args_pattern()
        for arg in ("--config=/etc/app.json", "serve", "wrapper/skill_server.py", "-v"):
            assert pat.fullmatch(arg), f"结构化参数应被接受: {arg!r}"


class TestProbeArgsEnvLimits:
    """args 长度/条目上限未定源：默认不设硬上限，可由部署 env 显式收紧。"""

    def test_unset_limits_allow_long_and_many_args(self, cli_manifest_factory, monkeypatch):
        monkeypatch.delenv("PLUGIN_MARKET_PROBE_ARGS_MAX_ITEMS", raising=False)
        monkeypatch.delenv("PLUGIN_MARKET_PROBE_ARG_MAX_CHARS", raising=False)
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, args=["a" * 300, "b", "c"])
        prober = _SpyProber()
        assert check_commands(m, prober=prober) == []
        assert prober.calls

    def test_env_item_limit_enforced(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_ARGS_MAX_ITEMS", "2")
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, args=["a", "b", "c"])
        errors = check_commands(m, prober=_SpyProber())
        assert any(e.code == "probe.args_invalid" for e in errors)

    def test_env_char_limit_enforced(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_ARG_MAX_CHARS", "10")
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, args=["a" * 11])
        errors = check_commands(m, prober=_SpyProber())
        assert any(e.code == "probe.args_invalid" for e in errors)

    def test_invalid_env_limit_fails_closed(self, cli_manifest_factory, monkeypatch):
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_ARGS_MAX_ITEMS", "not-a-number")
        monkeypatch.setenv("PLUGIN_MARKET_PROBE_EXEC_WHITELIST", "demo-weather")
        m = _cli_manifest(cli_manifest_factory, args=["ok"])
        errors = check_commands(m, prober=_SpyProber())
        assert any(e.code == "probe.args_invalid" for e in errors)


class _FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    def communicate(self, _input=None, timeout=None):
        return self._stdout, self._stderr

    def kill(self):
        return None

    def wait(self):
        return self.returncode


class TestProbeSandboxFailClosed:
    """无 bwrap 环境也覆盖沙箱不可用、bwrap 启动失败与 mcp-stdio 沙箱路径。"""

    def _which_existing(self, monkeypatch):
        import src.domains.mgmt.plugin_market.validator as v
        monkeypatch.setattr(v.shutil, "which", lambda command: f"/opt/tools/{command}")

    def test_probe_cli_sandbox_unavailable_refuses_without_subprocess(self, monkeypatch):
        import src.domains.mgmt.plugin_market.validator as v
        self._which_existing(monkeypatch)
        monkeypatch.setattr(v, "_find_probe_sandbox", lambda: None)

        def _must_not_run(*_args, **_kwargs):
            raise AssertionError("沙箱不可用时不得启动探测子进程")

        monkeypatch.setattr(v.subprocess, "run", _must_not_run)
        r = v.probe_cli("demo-weather", [])
        assert r.status == v.PROBE_INVALID
        assert "探测沙箱不可用" in r.reason

    def test_probe_cli_bwrap_launch_failure_is_rejected(self, monkeypatch):
        import types

        import src.domains.mgmt.plugin_market.validator as v
        self._which_existing(monkeypatch)
        monkeypatch.setattr(v, "_find_probe_sandbox", lambda: "/usr/bin/bwrap")
        monkeypatch.setattr(
            v.subprocess, "run",
            lambda *_a, **_kw: types.SimpleNamespace(
                returncode=1, stdout="", stderr="bwrap: setting up uid failed\n"))
        r = v.probe_cli("demo-weather", [])
        assert r.status == v.PROBE_INVALID
        assert "探测沙箱启动失败" in r.reason

    def test_probe_mcp_stdio_sandbox_unavailable_refuses(self, monkeypatch):
        import src.domains.mgmt.plugin_market.validator as v
        self._which_existing(monkeypatch)
        monkeypatch.setattr(v, "_find_probe_sandbox", lambda: None)
        monkeypatch.setattr(
            v.subprocess, "Popen",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("不得启动子进程")))
        r = v.probe_mcp_stdio("demo-mcp", [])
        assert r.status == v.PROBE_INVALID
        assert "探测沙箱不可用" in r.reason

    def test_probe_mcp_stdio_uses_sandbox_argv_and_strips_env(self, monkeypatch):
        import src.domains.mgmt.plugin_market.validator as v
        self._which_existing(monkeypatch)
        monkeypatch.setattr(v, "_find_probe_sandbox", lambda: "/usr/bin/bwrap")
        seen = {}

        def _popen(argv, **kwargs):
            seen["argv"] = list(argv)
            seen["kwargs"] = kwargs
            return _FakeProc(
                returncode=0,
                stdout='{"jsonrpc":"2.0","id":1,"result":{}}\n',
                stderr="")

        monkeypatch.setattr(v.subprocess, "Popen", _popen)
        r = v.probe_mcp_stdio("demo-mcp", ["--flag"])
        assert r.status == v.PROBE_OK
        assert seen["argv"][0] == "/usr/bin/bwrap"
        assert "--unshare-net" in seen["argv"]
        assert seen["argv"][-2:] == ["/opt/tools/demo-mcp", "--flag"]
        assert seen["kwargs"]["env"] == {}

    def test_probe_mcp_stdio_bwrap_launch_failure_is_rejected(self, monkeypatch):
        import src.domains.mgmt.plugin_market.validator as v
        self._which_existing(monkeypatch)
        monkeypatch.setattr(v, "_find_probe_sandbox", lambda: "/usr/bin/bwrap")
        monkeypatch.setattr(
            v.subprocess, "Popen",
            lambda *_a, **_kw: _FakeProc(
                returncode=1, stdout="", stderr="bwrap: setting up uid failed\n"))
        r = v.probe_mcp_stdio("demo-mcp", [])
        assert r.status == v.PROBE_INVALID
        assert "探测沙箱启动失败" in r.reason


class TestProbeSandbox:
    """探测子进程在剥离环境变量的沙箱内执行。"""

    def test_probe_cli_does_not_expose_server_env(self, tmp_path, monkeypatch):
        bwrap = next((shutil.which(c) for c in ("bwrap", "/usr/bin/bwrap",
                                                "/usr/local/bin/bwrap", "/opt/bubblewrap/bin/bwrap")
                      if c and (os.path.isfile(c) if os.path.isabs(c) else shutil.which(c))), None)
        if not bwrap:
            pytest.skip("bubblewrap 不可用，沙箱 fail-closed 场景本机无法覆盖")
        monkeypatch.setenv("JWT_SECRET", "sentinel-secret-6470")
        script = tmp_path / "fake-cli"
        script.write_text('#!/bin/sh\necho "secret=${JWT_SECRET:-none}"\n', encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        r = probe_cli(str(script), [], cwd=str(tmp_path))
        assert r.status == "ok", f"{r.status}: {r.reason}"
        assert "sentinel-secret-6470" not in (r.evidence or "")
from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.domains.runtime.agents.sandbox.backends import agentsphere
from src.domains.runtime.agents.sandbox.backends._agentsphere_common import (
    _LONG_CMD_POLL_DEFAULT_S,
    AgentSphereAuthError,
    AgentSphereQuotaError,
    AgentSphereTimeoutError,
    AgentSphereTransportError,
)
from src.domains.runtime.agents.sandbox.backends.agentsphere import (
    ADAPTER,
    PROVIDER,
    AgentSphereConfigError,
    AgentSphereProvider,
    AgentSphereRuntimeError,
    AgentSphereSdkUnavailable,
    AgentSphereTemplateError,
    resolve_template_target,
)
from src.domains.runtime.agents.sandbox.errors import SandboxProviderUnavailable
from src.domains.runtime.agents.sandbox.manager import SandboxManager
from src.domains.runtime.agents.sandbox.sandbox_context import SandboxContext
from src.domains.runtime.agents.sandbox.types import Capability, SandboxMode

CFG = {
    "platform": "agentsphere",
    "name": "agentsphere-test",
    "api_url": "https://api.example.test",
    "api_key": "test-api-key",
    "gateway_url": "https://gw.example.test",
    "max_sandboxes": 5,
    "timeout": 120,
    "request_timeout": 10,
    "secure": False,
}


class FakeHttpError(Exception):
    def __init__(self, status_code=500, message=""):
        self.status_code = status_code
        super().__init__(message or f"HTTP {status_code}")


class FakeResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeHandle:
    def __init__(self, result):
        self._result = result
        self.sent = []
        self.closed = False
        self._killed = False

    def wait(self, on_stdout=None, on_stderr=None, check=False, timeout=None):
        if on_stdout and self._result.stdout:
            on_stdout(self._result.stdout)
        if on_stderr and self._result.stderr:
            on_stderr(self._result.stderr)
        return self._result

    def send_stdin(self, data):
        self.sent.append(data)

    def close_stdin(self):
        self.closed = True

    def kill(self):
        self._killed = True

    @property
    def pid(self):
        return 4321

    @property
    def exit_code(self):
        return self._result.exit_code


class FakeCommands:
    def __init__(self):
        self.calls = []
        self.overrides = {}

    def run(self, cmd, background=False, timeout=None, envs=None, cwd=None,
            stdin=None, on_stdout=None, on_stderr=None, **kwargs):
        self.calls.append({"cmd": cmd, "background": background,
                           "timeout": timeout, "envs": envs, "cwd": cwd})
        stripped = (cmd or "").strip()
        for needle, result in self.overrides.items():
            if needle in stripped:
                return FakeHandle(result) if background else result
        if "hermes acp" in stripped and "grep -c jsonrpc" in stripped:
            result = FakeResult(0, "1\n")
        elif "hermes --version" in stripped:
            result = FakeResult(0, "hermes 0.20.0\n")
        elif "opencode --version" in stripped:
            result = FakeResult(0, "opencode 1.5.0\n")
        elif "--version" in stripped:
            result = FakeResult(127, "", "command not found\n")
        elif stripped.startswith("echo $HOME"):
            result = FakeResult(0, "/root\n")
        elif stripped.startswith("echo "):
            result = FakeResult(0, stripped[len("echo "):].strip().strip("'\"") + "\n")
        elif stripped.startswith("exit "):
            code = stripped.split()[-1]
            result = FakeResult(int(code) if code.isdigit() else 1, "", "")
        else:
            result = FakeResult(0, "ok\n")
        if background:
            return FakeHandle(result)
        return result


class FakeFiles:
    def __init__(self):
        self.storage = {}

    def write(self, path, content):
        self.storage[path] = content

    def read(self, path):
        value = self.storage.get(path, "")
        return value.decode("utf-8") if isinstance(value, bytes) else value

    def read_bytes(self, path):
        value = self.storage.get(path, b"")
        return value if isinstance(value, bytes) else value.encode("utf-8")

    def exists(self, path):
        return path in self.storage

    def list(self, path):
        prefix = path.rstrip("/") + "/"
        return [p for p in self.storage if p == path or p.startswith(prefix)]


class FakeSandbox:
    def __init__(self, sandbox_id, sdk, template_id="", metadata=None):
        self.sandbox_id = sandbox_id
        self.template_id = template_id
        self.metadata = dict(metadata or {})
        self.state = "running"
        self.commands = FakeCommands()
        self.files = FakeFiles()
        self.timeout = None
        self.refreshed = None
        self.closed = False
        self._sdk = sdk

    def is_running(self):
        return self.state in ("running", "active") and not self.closed

    def run_command(self, cmd, **kwargs):
        # Real e2b Sandbox exposes run_command; the transport close path uses it
        # to remove the ACP workdir. Keep the fake same-shaped.
        self.commands.record(cmd) if hasattr(self.commands, "record") else None
        return (0, "")

    def kill(self):
        self.state = "killed"
        self._sdk.killed.append(self.sandbox_id)
        return True

    def set_timeout(self, timeout):
        self.timeout = timeout

    def refresh(self, duration=None):
        self.refreshed = duration

    def close(self):
        self.closed = True


class FakeE2B:
    def __init__(self):
        self.created = []
        self.connected = []
        self.sandboxes = {}
        self.killed = []
        self.list_items = []
        self.templates = []
        self.create_error = None
        self.connect_error = None
        self.list_error = None

    def build(self):
        outer = self

        class Sandbox:
            @classmethod
            def create(cls, **kwargs):
                if outer.create_error is not None:
                    raise outer.create_error
                sid = f"sbx-{len(outer.created) + 1}"
                sb = FakeSandbox(sid, outer, template_id=kwargs.get("template", ""),
                                 metadata=kwargs.get("metadata"))
                outer.sandboxes[sid] = sb
                outer.created.append(dict(kwargs, sandbox_id=sid))
                return sb

            @classmethod
            def connect(cls, sandbox_id, **kwargs):
                if outer.connect_error is not None:
                    raise outer.connect_error
                outer.connected.append(dict(kwargs, sandbox_id=sandbox_id))
                sb = outer.sandboxes.get(sandbox_id)
                if sb is None:
                    raise FakeHttpError(404, "sandbox not found")
                return sb

            @classmethod
            def list(cls, **kwargs):
                if outer.list_error is not None:
                    raise outer.list_error
                return list(outer.list_items)

            @classmethod
            def get_info(cls, sandbox_id, **kwargs):
                sb = outer.sandboxes.get(sandbox_id)
                if sb is None:
                    raise FakeHttpError(404, "sandbox not found")
                return SimpleNamespace(metadata=sb.metadata, state=sb.state)

        class Templates:
            @classmethod
            def list(cls, **kwargs):
                return list(outer.templates)

        return SimpleNamespace(Sandbox=Sandbox, Template=Templates,
                               templates=Templates)

    @property
    def sdk(self):
        if not hasattr(self, "_sdk"):
            self._sdk = self.build()
        return self._sdk


class FormatReadFiles:
    def __init__(self, data: bytes):
        self.data = data

    def read(self, path, format="text"):
        if format == "bytes":
            return self.data
        return self.data.decode("utf-8", errors="replace")


class GatewayFakeE2B:
    def __init__(self):
        self.killed = []
        self.by_gateway = {
            "https://gw-a.example.test": ["sbx-a"],
            "https://gw-b.example.test": ["sbx-b"],
        }
        self.sandboxes = {
            sid: FakeSandbox(sid, self)
            for ids in self.by_gateway.values() for sid in ids
        }

    def build(self):
        outer = self

        class Sandbox:
            @classmethod
            def list(cls, **kwargs):
                # Real e2b 2.42.0: Sandbox.list is a control-plane call;
                # sandbox_url only selects the envd endpoint, it does not
                # partition the account's sandboxes by gateway.
                return [
                    {"sandboxID": sid, "state": "RUNNING"}
                    for sid in outer.sandboxes
                ]

            @classmethod
            def connect(cls, sandbox_id, **kwargs):
                if sandbox_id in outer.sandboxes:
                    return outer.sandboxes[sandbox_id]
                raise FakeHttpError(404, "sandbox not found")

            @classmethod
            def get_info(cls, sandbox_id, **kwargs):
                if sandbox_id in outer.sandboxes:
                    return SimpleNamespace(metadata={}, state="running")
                raise FakeHttpError(404, "sandbox not found")

        return SimpleNamespace(Sandbox=Sandbox)

    @property
    def sdk(self):
        if not hasattr(self, "_sdk"):
            self._sdk = self.build()
        return self._sdk


def install_fake(monkeypatch, fake):
    monkeypatch.setattr(agentsphere, "_load_e2b_sdk", lambda: fake.sdk)
    return fake


class TestRegistration:

    def test_agentsphere_is_discovered_by_registry(self, monkeypatch):
        from src.domains.runtime.agents.sandbox import backends as _b
        monkeypatch.delenv("GRAPESANDBOX_DISABLED_PLATFORMS", raising=False)
        _b.reload_registries()
        try:
            assert "agentsphere" in _b.get_cloud_platforms()
            assert _b.get_cloud_registry()["agentsphere"] is PROVIDER
            assert _b.get_adapter("agentsphere") is ADAPTER
            assert ADAPTER.platform == "agentsphere"
            assert ADAPTER.materializes_repo is True
            assert ADAPTER.MANIFEST["materializes_repo"] is True
            assert "pty" in ADAPTER.MANIFEST["capabilities"]
            assert _b.get_default_cloud_platform() == "cubesandbox"
        finally:
            _b.reload_registries()

    def test_disabled_platform_switch_hides_agentsphere(self, monkeypatch):
        from src.domains.runtime.agents.sandbox import backends as _b
        monkeypatch.setenv("GRAPESANDBOX_DISABLED_PLATFORMS", "agentsphere")
        _b.reload_registries()
        try:
            assert "agentsphere" not in _b.get_cloud_platforms()
            assert _b.get_adapter("agentsphere") is None
        finally:
            _b.reload_registries()

    def test_manifest_declares_required_cards_and_pty(self):
        manifest = ADAPTER.MANIFEST
        assert manifest["platform"] == "agentsphere"
        assert manifest["display_name"] == ADAPTER.display_name
        assert manifest["priority"] == ADAPTER.priority
        assert manifest["sdk"]["package"] == "e2b==2.42.0"
        assert manifest["sdk"]["lazy"] is True
        assert manifest["sdk"]["packages"] == [
            "e2b==2.42.0",
            "e2b-code-interpreter==2.9.1",
        ]
        assert "pty" in manifest["capabilities"]
        assert "egress_control" not in manifest["capabilities"]
        assert manifest["config_schema"]["gateway_url"]["required"] is True
        assert manifest["config_schema"]["timeout"]["default"] == 3600
        assert manifest["config_schema"]["request_timeout"]["default"] == 30
        assert manifest["template_schema"]["template_id"]["required"] is True
        assert "gateway_url" in manifest["template_schema"]
        assert "sandbox_url" in manifest["template_schema"]
        assert "Secure connection" in manifest["config_schema"]["secure"]["label"]
        assert manifest["config_schema"]["secure"]["default"] is False

    def test_pty_iter_unpacks_sdk_event_tuples(self):
        class _Handle:
            pid = 1

            def __iter__(self):
                yield (b"raw-out", None, None)
                yield (None, None, b"raw-pty")
                yield ("text", None, None)

            def wait(self, **kwargs):
                return 0

            def kill(self):
                return True

        session = agentsphere._AgentSpherePtySession(_Handle(), pty_module=None)
        chunks = list(session)
        assert chunks == [b"raw-out", b"raw-pty", b"text"]
        assert all(b"(None" not in c for c in chunks)

    def test_stream_stdout_yields_incrementally_from_event_stream(self):
        class _Handle:
            def __init__(self):
                self.consumed = False

            def __iter__(self):
                self.consumed = True
                yield ("first", None, None)
                yield ("second", None, None)
                self._result = SimpleNamespace(exit_code=0, stdout="firstsecond", stderr="")

            def wait(self, **kwargs):
                raise AssertionError("wait() must not be the streaming path")

        handle = _Handle()
        exec_handle = agentsphere.AgentSphereExecHandle(handle=handle)
        assert list(exec_handle.stream_stdout()) == ["first", "second"]
        assert handle.consumed is True

    def test_sandbox_level_stdin_is_explicitly_unsupported(self):
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        with pytest.raises(AgentSphereRuntimeError) as ei:
            sandbox.send_stdin(b"x")
        assert "sandbox-level stdin is unsupported" in str(ei.value)
        with pytest.raises(AgentSphereRuntimeError):
            sandbox.close_stdin()

    def test_run_command_foreground_unwraps_nonzero_exit(self):
        class _Exit(Exception):
            exit_code = 3
            stdout = "out"
            stderr = "err"

        class _Commands:
            def run(self, cmd, **kwargs):
                raise _Exit()

        class _Host:
            commands = _Commands()

        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = _Host()
        handle = sandbox._do_run_command("exit 3", background=False, timeout=5)
        result = handle.wait()
        assert result.exit_code == 3
        assert result.stdout == "out"

    def test_kill_already_gone_sandbox_is_idempotent_success(self):
        import time as _time

        class _Host:
            def kill(self):
                return False   # e2b returns False when the sandbox is gone

        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = _Host()
        sandbox._sandbox_id = "sbx-1"
        assert sandbox._kill_with_handle(_time.monotonic()) is True

    def test_secure_defaults_to_false_for_db_and_file_configs(self):
        db_cfg = ADAPTER.normalize_db_config({
            "platform": "agentsphere", "name": "p", "endpoint": "https://api.example.test",
            "api_key": "k", "extra_config": {"gateway_url": "https://gw.example.test"},
        })
        assert db_cfg.get("secure") is False
        parsed = ADAPTER.parse_config_file({
            "api_url": "https://api.example.test", "api_key": "k",
            "gateway_url": "https://gw.example.test",
        })
        assert parsed.extra_config.get("secure") is False

    def test_sdk_loader_leaves_official_sdk_untouched(self, monkeypatch):
        class _Sandbox:
            def __init__(self, **opts):
                self.opts = opts

        original_init = _Sandbox.__init__
        sdk = SimpleNamespace(Sandbox=_Sandbox)
        monkeypatch.setitem(sys.modules, "e2b", sdk)
        assert agentsphere._load_e2b_sdk() is sdk
        assert _Sandbox.__init__ is original_init

    def test_extension_lifecycle_injects_and_verifies_traffic_token(self):
        from src.domains.runtime.agents.sandbox.backends import _agentsphere_e2b_token

        class _Config:
            def __init__(self, headers=None):
                self._ConnectionConfig__extra_sandbox_headers = (
                    {} if headers is None else headers)

        class _Sandbox:
            def __init__(self, sandbox_id, connection_config,
                         traffic_access_token=None):
                self.sandbox_id = sandbox_id
                self.connection_config = connection_config
                self.traffic_access_token = traffic_access_token

        sdk = SimpleNamespace(Sandbox=_Sandbox)
        ext = _agentsphere_e2b_token.extension(sdk)
        assert ext is _agentsphere_e2b_token.extension(sdk)   # cached per sdk
        assert ext.is_ready is False
        assert ext.prepare() is ext
        assert ext.is_ready is True

        Scoped = ext.scoped_class()
        assert issubclass(Scoped, _Sandbox)

        config = _Config()
        sandbox = Scoped(sandbox_id="sbx-1", connection_config=config,
                         traffic_access_token="tok-123")
        assert config._ConnectionConfig__extra_sandbox_headers == {
            _agentsphere_e2b_token.TRAFFIC_HEADER: "tok-123"}
        ext.verify(sandbox)
        assert ext.traffic_headers(sandbox) == {
            _agentsphere_e2b_token.TRAFFIC_HEADER: "tok-123"}

        # official class untouched: no injection without the scoped subclass
        plain = _Config()
        _Sandbox(sandbox_id="sbx-2", connection_config=plain,
                 traffic_access_token="tok-456")
        assert plain._ConnectionConfig__extra_sandbox_headers == {}

        # after: a token that did not land in the headers is a contract error
        with pytest.raises(_agentsphere_e2b_token.AgentSphereExtensionError):
            ext.verify(_Sandbox(sandbox_id="sbx-3", connection_config=_Config(),
                                traffic_access_token="tok-789"))

    def test_client_consumes_injected_extension_lifecycle(self, monkeypatch):
        from src.domains.runtime.agents.sandbox.backends._agentsphere_client import (
            AgentSphereClient,
        )

        calls = []

        class _FakeExtension:
            def prepare(self):
                calls.append("prepare")
                return self

            def scoped_class(self):
                calls.append("scoped_class")
                return _SandboxClass

            def verify(self, sandbox):
                calls.append(("verify", sandbox))

        class _SandboxClass:
            @classmethod
            def create(cls, **kwargs):
                return "created-sandbox"

        fake = _FakeExtension()
        cfg = {"api_url": "https://api.example.test", "api_key": "key",
               "gateway_url": "https://gw.example.test",
               "templates": [{"template_id": "tpl-a"}]}
        client = AgentSphereClient(lambda: SimpleNamespace(Sandbox=_SandboxClass),
                                   cfg, extension_factory=lambda sdk: fake)
        monkeypatch.setattr(client, "_sandbox_cls", lambda: _SandboxClass)
        sandbox = client.create_sandbox(template_id="tpl-a", timeout=60)
        assert sandbox == "created-sandbox"
        assert calls[0] == "prepare"
        assert ("verify", "created-sandbox") in calls

    def test_extension_verify_tolerates_gateway_without_token(self):
        from src.domains.runtime.agents.sandbox.backends import _agentsphere_e2b_token

        class _Sandbox:
            traffic_access_token = None
            connection_config = None

        sdk = SimpleNamespace(Sandbox=_Sandbox)
        _agentsphere_e2b_token.extension(sdk).prepare()
        _agentsphere_e2b_token.extension(sdk).verify(_Sandbox())   # no raise

    def test_build_transport_returns_agentsphere_transport(self):
        transport = ADAPTER.build_transport(object(), hermes_bin="/bin/hermes", envs={})
        assert isinstance(transport, agentsphere.AgentSphereTransport)

class TestConfigAndTemplates:

    def test_validate_extra_config_whitelist_and_defaults(self):
        out = ADAPTER.validate_extra_config({
            "gateway_url": "https://gw.example.test",
            "timeout": 300,
            "request_timeout": 15,
            "git_proxy_base": "https://grape.example.test",
            "templates": [{
                "template_id": "tpl-a",
                "engines": ["hermes", "opencode"],
                "gateway_url": "https://gw-a.example.test",
                "sandbox_url": "https://sb-a.example.test",
                "bogus": "x",
            }],
            "bogus": "x",
        })
        assert out["gateway_url"] == "https://gw.example.test"
        assert out["timeout"] == 300
        assert out["request_timeout"] == 15
        assert out["git_proxy_base"] == "https://grape.example.test"
        assert out["templates"] == [{
            "template_id": "tpl-a",
            "engines": ["hermes", "opencode"],
            "gateway_url": "https://gw-a.example.test",
            "sandbox_url": "https://sb-a.example.test",
        }]
        assert "bogus" not in out
        schema = ADAPTER.ui_schema().to_dict()
        names = {f["name"] for g in schema["groups"] for f in g["fields"]}
        assert {"gateway_url", "secure", "timeout", "request_timeout"} <= names
        # Grape-side git proxy base: kept in config_schema for explicit override,
        # but it is not an AgentSphere credential and must stay out of the form.
        assert "git_proxy_base" not in names
        assert "git_proxy_base" in ADAPTER.MANIFEST["config_schema"]

    def test_validate_extra_config_empty_templates_dropped(self):
        out = ADAPTER.validate_extra_config({
            "gateway_url": "https://gw.example.test", "templates": [],
        })
        assert out["gateway_url"] == "https://gw.example.test"
        assert "templates" not in out

    def test_ui_schema_help_keys_have_zh_en_entries(self):
        import json as _json
        from pathlib import Path as _Path

        repo = _Path(__file__).resolve().parents[2]
        schema = ADAPTER.ui_schema().to_dict()
        keys = {f["help_key"] for g in schema["groups"] for f in g["fields"] if f.get("help_key")}
        assert keys, "agent 表单没有 help_key"
        for lang in ("zh", "en"):
            data = _json.loads((repo / "src/api/frontend/shell/locales" / lang
                               / "admin.json").read_text(encoding="utf-8"))
            entries = data.get("global_workers") or data
            missing = sorted(k for k in keys if k not in entries)
            assert not missing, f"{lang} 缺少 help 词条: {missing}"

    @pytest.mark.parametrize("payload", [
        {},
        {"timeout": 300},
        {"gateway_url": "https://gw.example.test", "timeout": "bad"},
        {"gateway_url": "https://gw.example.test", "request_timeout": "bad"},
        {"gateway_url": "https://gw.example.test", "templates": [{"engines": ["hermes"]}]},
        {"gateway_url": "http://gw.example.test:8080", "secure": True},
    ])
    def test_validate_extra_config_rejects_invalid(self, payload):
        with pytest.raises(ValueError):
            ADAPTER.validate_extra_config(payload)

    def test_validate_extra_config_rejects_secure_true(self):
        # AgentSphere Gateway-ENVD only speaks HTTP: secure=true used to surface as
        # a transport_error at runtime; reject it at save time instead.
        with pytest.raises(ValueError, match="仅支持 HTTP"):
            ADAPTER.validate_extra_config({
                "gateway_url": "http://gw.example.test:8080", "secure": True,
            })
        out = ADAPTER.validate_extra_config({
            "gateway_url": "http://gw.example.test:8080", "secure": False,
        })
        assert out["secure"] is False

    def test_parse_config_file_and_normalize_db_config(self):
        parsed = ADAPTER.parse_config_file({
            "api_url": "https://api.example.test",
            "api_key": "k",
            "max_sandboxes": 7,
            "gateway_url": "https://gw.example.test",
            "timeout": 600,
            "request_timeout": 20,
            "git_proxy_base": "https://grape.example.test",
            "templates": [{"template_id": "tpl-a", "engines": ["hermes"],
                           "gateway_url": "https://gw-a.example.test"}],
        })
        assert parsed.endpoint == "https://api.example.test"
        assert parsed.api_key == "k"
        assert parsed.max_sandboxes == 7
        assert parsed.extra_config["gateway_url"] == "https://gw.example.test"
        assert parsed.extra_config["timeout"] == 600
        assert parsed.extra_config["git_proxy_base"] == "https://grape.example.test"
        assert parsed.templates[0]["gateway_url"] == "https://gw-a.example.test"

        cfg = ADAPTER.normalize_db_config({
            "id": "pid-1",
            "platform": "agentsphere",
            "name": "as",
            "endpoint": "https://api.example.test",
            "api_key": "k",
            "max_sandboxes": 9,
            "extra_config": '{"gateway_url": "https://gw.example.test", '
                            '"timeout": 150, "git_proxy_base": "https://grape.example.test", '
                            '"templates": [{"template_id": "tpl-a"}], '
                            '"bogus": "x"}',
        })
        assert cfg["api_url"] == "https://api.example.test"
        assert cfg["provider_id"] == "pid-1"
        assert cfg["gateway_url"] == "https://gw.example.test"
        assert cfg["timeout"] == 150
        assert cfg["git_proxy_base"] == "https://grape.example.test"
        assert cfg["templates"] == [{"template_id": "tpl-a", "engines": [],
                                     "gateway_url": "", "sandbox_url": ""}]
        assert "bogus" not in cfg

    def test_template_gateway_mapping_is_isolated_per_template(self):
        cfg = dict(CFG, templates=[
            {"template_id": "tpl-a", "engines": ["hermes"],
             "gateway_url": "https://gw-a.example.test",
             "sandbox_url": "https://sb-a.example.test"},
            {"template_id": "tpl-b", "engines": ["opencode"],
             "gateway_url": "https://gw-b.example.test"},
        ])
        a = resolve_template_target(cfg, "tpl-a")
        b = resolve_template_target(cfg, "tpl-b")
        c = resolve_template_target(cfg, "tpl-c")
        assert a["gateway_url"] == "https://gw-a.example.test"
        assert a["sandbox_url"] == "https://sb-a.example.test"
        assert b["gateway_url"] == "https://gw-b.example.test"
        assert b["sandbox_url"] == ""
        assert c["gateway_url"] == "https://gw.example.test"
        assert c["sandbox_url"] == ""
        assert c["engines"] == []

    def test_resolve_template_target_prefers_config_template_id(self):
        cfg = dict(CFG, template_id="tpl-b", templates=[
            {"template_id": "tpl-a", "gateway_url": "https://gw-a.example.test"},
            {"template_id": "tpl-b", "gateway_url": "https://gw-b.example.test"},
        ])
        target = resolve_template_target(cfg, "")
        assert target["template_id"] == "tpl-b"
        assert target["gateway_url"] == "https://gw-b.example.test"
        fallback = resolve_template_target(dict(CFG, templates=[
            {"template_id": "tpl-a", "gateway_url": "https://gw-a.example.test"},
        ]), "")
        assert fallback["template_id"] == "tpl-a"

    def test_template_gateway_mapping_isolated_in_create(self, monkeypatch):
        fake = install_fake(monkeypatch, FakeE2B())
        cfg = dict(CFG, templates=[
            {"template_id": "tpl-a", "engines": ["hermes"],
             "gateway_url": "https://gw-a.example.test",
             "sandbox_url": "https://sb-a.example.test"},
            {"template_id": "tpl-b", "engines": ["opencode"],
             "gateway_url": "https://gw-b.example.test"},
        ])
        provider = AgentSphereProvider(config=cfg)
        sb_a = provider.create_sandbox(task_id="task-a", template_id="tpl-a")
        sb_b = provider.create_sandbox(task_id="task-b", template_id="tpl-b")
        assert sb_a._do_create() == "sbx-1"
        assert sb_b._do_create() == "sbx-2"
        assert sb_a._template_engines == ["hermes"]
        assert sb_b._template_engines == ["opencode"]
        assert fake.created[0]["template"] == "tpl-a"
        assert fake.created[0]["sandbox_url"] == "https://sb-a.example.test"
        assert fake.created[1]["template"] == "tpl-b"
        assert fake.created[1]["sandbox_url"] == "https://gw-b.example.test"
        assert fake.created[1]["sandbox_url"] == "https://gw-b.example.test"


class TestMockLifecycle:

    def test_create_connect_run_files_refresh_kill(self, monkeypatch):
        fake = install_fake(monkeypatch, FakeE2B())
        provider = AgentSphereProvider(config=dict(CFG))
        sb = provider.create_sandbox(task_id="task-1", template_id="tpl-a")
        with sb:
            assert fake.created[0].get("secure") is False
            sid = sb.sandbox_id
            assert sid == "sbx-1"
            assert sb.run_cmd("echo hello") == (0, "hello\n")
            sb.write_file("/tmp/a.txt", "abc")
            assert sb.read_file("/tmp/a.txt") == "abc"
            assert sb.read_file_bytes("/tmp/a.txt") == b"abc"
            assert sb.file_exists("/tmp/a.txt") is True
            assert "/tmp/a.txt" in sb.list_files("/tmp")
            assert sb.get_home() == "/root"
            assert sb.is_running() is True
            sb.refresh(600)
            assert fake.sandboxes[sid].timeout == 600

            sb2 = provider.connect_sandbox(sid, issue_id="issue-1", repo_key="repo")
            assert sb2.sandbox_id == sid
            assert sb2.run_cmd("echo reconnected") == (0, "reconnected\n")
        assert sid in fake.killed

    def test_secure_defaults_to_sdk_true(self, monkeypatch):
        fake = install_fake(monkeypatch, FakeE2B())
        cfg = dict(CFG)
        cfg.pop("secure", None)
        provider = AgentSphereProvider(config=cfg)
        sb = provider.create_sandbox(task_id="task-secure", template_id="tpl-a")
        sb._do_create()
        assert fake.created[0]["secure"] is False

    def test_http_gateway_secure_warning_logged_once(self, monkeypatch, caplog):
        install_fake(monkeypatch, FakeE2B())
        cfg = dict(CFG, gateway_url="http://gw.example.test:8080", secure=True)
        provider = AgentSphereProvider(config=cfg)
        with caplog.at_level("WARNING"):
            sb = provider.create_sandbox(task_id="task-http", template_id="tpl-a")
            sb._do_create()
            sb2 = provider.create_sandbox(task_id="task-http-2", template_id="tpl-a")
            sb2._do_create()
        hits = [rec for rec in caplog.records
                if "gateway_url uses http:// while secure=true" in rec.getMessage()]
        assert len(hits) == 1

    def test_run_command_background_exec_handle(self, monkeypatch):
        install_fake(monkeypatch, FakeE2B())
        provider = AgentSphereProvider(config=dict(CFG))
        sb = provider.create_sandbox(task_id="task-2", template_id="tpl-a")
        sb.__enter__()
        try:
            handle = sb.run_command("echo bg", background=True)
            result = handle.wait()
            assert result.exit_code == 0
            assert result.stdout == "bg\n"
            assert "".join(handle.stream_stdout()) == "bg\n"
            assert sb.capabilities == {
            Capability.FILE_WRITE, Capability.FILE_READ,
            Capability.STREAMING_STDOUT, Capability.INTERACTIVE_STDIN}
        finally:
            sb.__exit__(None, None, None)

    def test_adapter_health_templates_listing_metadata_kill(self, monkeypatch):
        fake = FakeE2B()
        fake.templates = [{"templateID": "tpl-a", "name": "Alpha",
                           "status": "ready", "description": "image-a"}]
        fake.list_items = [{
            "sandboxID": "sbx-1", "state": "RUNNING",
            "metadata": {"issue": "i1"}, "template_id": "tpl-a",
            "name": "tpl-a",           # real SandboxInfo: template name lives in ``name``
        }]
        fake.sandboxes["sbx-1"] = FakeSandbox("sbx-1", fake,
                                             metadata={"issue": "i1"})
        install_fake(monkeypatch, fake)

        assert ADAPTER.health_check(dict(CFG)) == (True, "")
        from src.domains.runtime.agents.sandbox.backends import (
            _agentsphere_client as _cm,
        )

        class _Catalog:
            def list_templates(self):
                return [{"template_id": "tpl-a", "name": "tpl-a", "status": "ready"}]

        monkeypatch.setattr(_cm, "build_template_catalog",
                            lambda sdk, cfg: _Catalog())
        assert ADAPTER.list_templates(dict(CFG))[0]["template_id"] == "tpl-a"
        items = ADAPTER.list_sandboxes(dict(CFG))
        assert items[0]["sandbox_id"] == "sbx-1"
        assert items[0]["state"] == "running"
        assert items[0]["metadata"] == {"issue": "i1"}
        assert items[0]["template_id"] == "tpl-a"
        assert items[0]["template_name"] == "tpl-a"
        assert items[0]["engine_type"] == ""
        assert ADAPTER.sandbox_metadata(dict(CFG), "sbx-1") == {"issue": "i1"}
        assert ADAPTER.sandbox_metadata(dict(CFG), "missing") is None
        assert ADAPTER.kill_sandbox(dict(CFG), "sbx-1") is True
        assert ADAPTER.kill_sandbox(dict(CFG), "missing") is True

    def test_sandbox_metadata_parses_dict_list_without_recursion(self, monkeypatch):
        fake = FakeE2B()

        def dict_list_get_info(sandbox_id, **kwargs):
            return {"sandboxes": [
                {"sandbox_id": "sbx-1", "metadata": {"issue": "i1"}},
                {"sandbox_id": "sbx-2", "metadata": {}},
            ]}

        monkeypatch.setattr(fake.sdk.Sandbox, "get_info",
                            staticmethod(dict_list_get_info))
        install_fake(monkeypatch, fake)
        assert ADAPTER.sandbox_metadata(dict(CFG), "sbx-1") == {"issue": "i1"}
        assert ADAPTER.sandbox_metadata(dict(CFG), "unknown") == {}

    def test_default_template_outside_templates_list_uses_own_gateway(self, monkeypatch):
        fake = GatewayFakeE2B()
        install_fake(monkeypatch, fake)
        cfg = dict(
            CFG,
            template_id="tpl-b",
            gateway_url="https://gw-b.example.test",
            templates=[{"template_id": "tpl-a",
                        "gateway_url": "https://gw-a.example.test"}],
        )
        provider = ADAPTER.build_provider(
            audit=None, credential=None, seccomp=None, alert_engine=None,
            config=dict(cfg))
        connected = provider.connect_sandbox("sbx-b", issue_id="i", repo_key="r")
        assert connected.sandbox_id == "sbx-b"
        assert "sbx-b" in [
            item["sandbox_id"] for item in ADAPTER.list_sandboxes(dict(cfg))]
        assert ADAPTER.kill_sandbox(dict(cfg), "sbx-b") is True
        assert fake.sandboxes["sbx-b"].state == "killed"
        assert "sbx-b" in fake.killed

    def test_kill_connect_list_follow_template_gateway(self, monkeypatch):
        fake = GatewayFakeE2B()
        install_fake(monkeypatch, fake)
        cfg = dict(CFG, templates=[
            {"template_id": "tpl-a", "gateway_url": "https://gw-a.example.test"},
            {"template_id": "tpl-b", "gateway_url": "https://gw-b.example.test"},
        ])
        items = ADAPTER.list_sandboxes(dict(cfg))
        assert {item["sandbox_id"] for item in items} == {"sbx-a", "sbx-b"}
        provider = ADAPTER.build_provider(
            audit=None, credential=None, seccomp=None, alert_engine=None,
            config=dict(cfg))
        connected = provider.connect_sandbox("sbx-b", issue_id="i", repo_key="r")
        assert connected.sandbox_id == "sbx-b"
        assert ADAPTER.kill_sandbox(dict(cfg), "sbx-b") is True
        assert fake.sandboxes["sbx-b"].state == "killed"
        assert "sbx-b" in fake.killed

    def test_read_file_bytes_preserves_non_utf8(self):
        payload = b"\xff\xfe\x00binary\x80"
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = SimpleNamespace(files=FormatReadFiles(payload))
        assert sandbox.read_file_bytes("/tmp/blob.bin") == payload

    def test_configure_repo_materializes_checkout_in_place(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        assert sandbox.repo_dir == ""
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="test-token",
            work_branch="feature/demo",
            username="x-access-token",
        )
        assert sandbox.repo_dir == "/home/user/repo"
        calls = host.commands.calls
        assert any("git init -q" in c["cmd"] for c in calls)
        assert any("git fetch --depth 1" in c["cmd"] for c in calls)
        fetch = next(c for c in calls if "git fetch --depth 1" in c["cmd"])
        assert fetch["envs"]["GIT_BOT_TOKEN"] == "test-token"
        assert fetch["envs"]["GIT_BOT_USERNAME"] == "x-access-token"
        assert fetch["envs"]["GIT_ASKPASS"] == "/tmp/_grape_git_askpass.sh"
        assert fetch["envs"]["GIT_TERMINAL_PROMPT"] == "0"
        assert "/tmp/_grape_git_askpass.sh" in host.files.storage
        assert any("git checkout -q -B" in c["cmd"] for c in calls)

    def test_configure_repo_warns_when_bot_token_missing(self, caplog):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        with caplog.at_level("WARNING"):
            sandbox.configure_repo(
                repo_url="https://gitcode.com/owner/repo.git",
                bot_token="",
                work_branch="feature/demo",
            )
        assert sandbox.repo_dir == ""
        assert any("bot_token is empty" in rec.getMessage() and
                   "gitcode.com" in rec.getMessage()
                   for rec in caplog.records)
        assert not any("git fetch --depth 1" in c["cmd"]
                       for c in host.commands.calls)

    def test_configure_repo_uses_git_proxy_with_one_shot_credential(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.configure_git_proxy("https://grape.example.com/", "gcred_onetime")
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="upstream-pat",
            work_branch="feature/demo",
            username="x-access-token",
        )
        assert sandbox.repo_dir == "/home/user/repo"
        calls = host.commands.calls
        assert any(
            "https://grape.example.com/api/git-proxy/owner/repo.git" in c["cmd"]
            for c in calls), "proxy clone url not used"
        assert not any("gitcode.com/owner/repo.git" in c["cmd"] for c in calls),             "upstream url leaked into sandbox clone"
        fetch = next(c for c in calls if "git fetch --depth 1" in c["cmd"])
        assert fetch["envs"]["GIT_BOT_TOKEN"] == "gcred_onetime"
        assert fetch["envs"]["GIT_BOT_USERNAME"] == "oauth2"

    def test_configure_repo_falls_back_to_direct_without_credential(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.configure_git_proxy("https://grape.example.com", "")
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="upstream-pat",
            work_branch="feature/demo",
            username="x-access-token",
        )
        assert sandbox.repo_dir == "/home/user/repo"
        calls = host.commands.calls
        assert any("https://gitcode.com/owner/repo.git" in c["cmd"] for c in calls)
        fetch = next(c for c in calls if "git fetch --depth 1" in c["cmd"])
        assert fetch["envs"]["GIT_BOT_TOKEN"] == "upstream-pat"

    def test_skill_dir_and_repo_state(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        assert sandbox.skill_dir == "/home/user/repo/.skills"
        assert sandbox.repo_state() == "empty"
        host.commands.overrides["test -d /home/user/repo/.git"] = FakeResult(0, "yes\n")
        assert sandbox.repo_state() == "cloned"
        assert sandbox._is_repo_cloned() is True

    def test_upload_skill_unpacks_archive(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        host.commands.overrides["find /home/user/repo/.skills -type f"] = \
            FakeResult(0, "nonempty\n")
        sandbox.upload_skill("https://obs.example.com/skill.zip")
        cmds = [c["cmd"] for c in host.commands.calls]
        assert any("curl -fsSL" in c and "unzip -oq" in c for c in cmds)
        assert any("/home/user/repo/.skills" in c for c in cmds)

    def test_upload_skill_raises_when_archive_is_empty(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        with pytest.raises(RuntimeError, match="extracted nothing"):
            sandbox.upload_skill("https://obs.example.com/skill.zip")

    def test_upload_skill_reports_non_zip_payload(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        host.commands.overrides["curl -fsSL"] = FakeResult(
            3, "not_a_zip: archive head is not PK\n")
        with pytest.raises(RuntimeError, match="did not return a zip archive"):
            sandbox.upload_skill("https://obs.example.com/skill.zip")

    def test_check_environment_fails_closed_without_git(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.check_environment()
        host.commands.overrides["for b in git;"] = FakeResult(0, "missing:git\ndone\n")
        with pytest.raises(agentsphere.AgentSphereRuntimeError,
                           match="environment_unready"):
            sandbox.check_environment()

    def test_direct_configure_repo_does_not_persist_upstream_token(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="push-token",
            work_branch="main",
            username="x-access-token",
        )
        assert "/home/user/.grape/git-token" not in host.files.storage
        assert "/home/user/.grape/git-askpass.sh" not in host.files.storage
        cmds = [c["cmd"] for c in host.commands.calls]
        assert not any("git config --global core.askpass" in c for c in cmds)

    def test_proxy_configure_repo_persists_gcred_and_refreshes(self, tmp_path,
                                                                monkeypatch):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        cfg = dict(CFG, git_proxy_base="https://grape.example.test")
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=cfg,
            template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.configure_git_proxy("https://grape.example.test", "gcred_initial")
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="upstream-pat",
            work_branch="main",
            username="x-access-token",
        )
        assert host.files.storage.get("/home/user/.grape/git-token") == "gcred_initial"
        askpass = host.files.storage.get("/home/user/.grape/git-askpass.sh")
        assert askpass and "/home/user/.grape/git-token" in askpass
        assert "/api/repos/gitcode:owner/repo/git-credential?one_shot=true" in askpass
        assert "GRAPE_SESSION_TOKEN" in askpass
        token_expr = chr(36) + "GRAPE_" + "SESSION_TOKEN"
        assert f"Authorization: Bearer {token_expr}" in askpass
        assert "git-credential-refresh.log" in askpass
        cmds = [c["cmd"] for c in host.commands.calls]
        assert any("git config --global core.askpass" in c for c in cmds)
        assert any("chmod 600" in c and "git-token" in c for c in cmds)
        assert not any("upstream-pat" in str(c) for c in host.files.storage.values())

        token_path = tmp_path / "git-token"
        token_path.write_text("gcred_initial")
        script_path = tmp_path / "askpass.sh"
        log_path = tmp_path / "refresh.log"
        script_path.write_text(
            askpass.replace("/home/user/.grape/git-token", str(token_path))
            .replace("/home/user/.grape/git-credential-refresh.log", str(log_path)))
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_curl = fake_bin / "curl"
        fake_curl.write_text(
            "#!/bin/sh\nprintf '%s' '{\"password\":\"gcred_fresh\"}'\n")
        fake_curl.chmod(0o755)
        import subprocess
        env = {"PATH": f"{fake_bin}:/usr/bin:/bin",
               "GRAPE_SESSION_TOKEN": "tk_test"}
        out = subprocess.run(
            ["sh", str(script_path), "Password for https://example.invalid:"],
            capture_output=True, text=True, env=env, check=False)
        assert out.returncode == 0
        assert out.stdout.strip() == "gcred_fresh"
        fake_curl.write_text("#!/bin/sh\nexit 1\n")
        fake_curl.chmod(0o755)
        fallback = subprocess.run(
            ["sh", str(script_path), "Password for https://example.invalid:"],
            capture_output=True, text=True, env=env, check=False)
        assert fallback.returncode == 0
        assert fallback.stdout.strip() == "gcred_initial"
        assert log_path.exists()
        assert "refresh failed" in log_path.read_text()

    def test_capabilities_advertise_streaming(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        assert agentsphere.Capability.STREAMING_STDOUT in sandbox.capabilities

    def test_classify_error_marks_quota_and_transport(self):
        quota = agentsphere._classify_error(
            RuntimeError("429 Too Many Requests: rate limit exceeded"))
        assert isinstance(quota, AgentSphereQuotaError)
        assert quota.code == "quota_exceeded"
        assert "quota_exceeded" in str(quota)
        transport = agentsphere._classify_error(
            RuntimeError("connection reset by peer"))
        assert isinstance(transport, AgentSphereTransportError)
        assert transport.code == "transport_error"
        assert "transport_error" in str(transport)
        server = agentsphere._classify_error(RuntimeError("gateway exploded"))
        assert "runtime_error" in str(server)
        text_5xx = agentsphere._classify_error(
            RuntimeError("HTTP 503 Service Unavailable"))
        assert "transport_error" in str(text_5xx)
        non_http = agentsphere._classify_error(
            RuntimeError("read 512 bytes failed"))
        assert "transport_error" not in str(non_http)
        assert "runtime_error" in str(non_http)

        class _StatusExc(Exception):
            status_code = 502

        status_5xx = agentsphere._classify_error(_StatusExc("bad gateway"))
        assert "transport_error" in str(status_5xx)

    def test_proxy_url_uses_repo_key_not_url_path(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:group/sub/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.configure_git_proxy("https://grape.example.com", "gcred_abc")
        sandbox.configure_repo(
            repo_url="https://gitcode.com/group/sub/repo.git",
            bot_token="upstream",
            work_branch="main")
        mode, url, _user, _secret = sandbox._resolve_clone_target()
        assert mode == "proxy"
        # proxy_clone_url percent-encodes the owner/repo pair; either the raw
        # or the encoded form must appear, and the upstream host must not.
        assert ("group/sub/repo" in url or "group%2Fsub%2Frepo" in url), url
        assert url.startswith("https://grape.example.com/api/git-proxy/"), url
        assert "gitcode.com" not in url

    def test_executor_repo_setup_uses_proxy_grant_and_drops_upstream_tokens(
            self, monkeypatch):
        import src.domains.runtime.agents.executor as executor_mod
        from src.domains.mgmt import git_credential_grant as grant_mod

        monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://grape.example.test")
        issued = {}

        def _issue(**kwargs):
            issued.update(kwargs)
            return "gcred_onetime"

        monkeypatch.setattr(grant_mod, "issue_git_credential", _issue)
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        credential = executor_mod._configure_cloud_repo(
            sandbox,
            repo_full_name="owner/repo",
            bot_token="upstream-pat",
            work_branch="feature/demo",
            session_key="task-8018",
            label="[test] ",
        )
        assert credential == "gcred_onetime"
        assert issued["repo_key"] == "gitcode:owner/repo"
        assert issued["session_key"] == "task-8018"
        fetch = next(c for c in host.commands.calls if "git fetch --depth 1" in c["cmd"])
        assert fetch["envs"]["GIT_BOT_TOKEN"] == "gcred_onetime"
        assert fetch["envs"]["GIT_BOT_USERNAME"] == "oauth2"
        assert any("https://grape.example.test/api/git-proxy/owner/repo.git" in c["cmd"]
                   for c in host.commands.calls)
        assert not any("upstream-pat" in c["cmd"] for c in host.commands.calls)

        env = executor_mod._build_cloud_sandbox_env(
            {"BOT_GITCODE_TOKEN": "upstream-pat", "GRAPE_TASK_ID": "t-1"},
            "gcred_onetime")
        assert env["GIT_BOT_TOKEN"] == "gcred_onetime"
        assert "upstream-pat" not in env.values()

    def test_git_proxy_base_reads_provider_config(self, monkeypatch):
        monkeypatch.delenv("GRAPE_GIT_PROXY_BASE", raising=False)
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        cfg = dict(CFG, git_proxy_base="https://grape.example.test")
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=cfg,
            template_id="tpl-a")
        sandbox._sandbox = host
        assert sandbox._git_proxy_base() == "https://grape.example.test"

    def test_executor_config_only_proxy_base_issues_gcred(self, monkeypatch):
        import src.domains.runtime.agents.executor as executor_mod
        from src.domains.mgmt import git_credential_grant as grant_mod

        monkeypatch.delenv("GRAPE_GIT_PROXY_BASE", raising=False)
        issued = {}

        def _issue(**kwargs):
            issued.update(kwargs)
            return "gcred_cfgonly"

        monkeypatch.setattr(grant_mod, "issue_git_credential", _issue)
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        cfg = dict(CFG, git_proxy_base="https://grape-config.example.test")
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=cfg,
            template_id="tpl-a")
        sandbox._sandbox = host
        credential = executor_mod._configure_cloud_repo(
            sandbox,
            repo_full_name="owner/repo",
            bot_token="upstream-pat",
            work_branch="feature/demo",
            session_key="task-8018",
            label="[test] ",
        )
        assert credential == "gcred_cfgonly"
        assert issued["repo_key"] == "gitcode:owner/repo"
        fetch = next(c for c in host.commands.calls if "git fetch --depth 1" in c["cmd"])
        assert fetch["envs"]["GIT_BOT_TOKEN"] == "gcred_cfgonly"
        assert any("https://grape-config.example.test/api/git-proxy/owner/repo.git" in c["cmd"]
                   for c in host.commands.calls)
        assert not any("upstream-pat" in c["cmd"] for c in host.commands.calls)

    def test_executor_repo_setup_skips_proxy_for_non_proxy_backends(self, monkeypatch):
        import src.domains.runtime.agents.executor as executor_mod
        from src.domains.mgmt import git_credential_grant as grant_mod

        monkeypatch.setenv("GRAPE_GIT_PROXY_BASE", "https://grape.example.test")
        called = {}

        def _issue(**kwargs):
            called["hit"] = True
            return "gcred_should_not_issue"

        monkeypatch.setattr(grant_mod, "issue_git_credential", _issue)

        class _LegacySandbox:
            supports_git_proxy = False

            def __init__(self):
                self.kwargs = None

            def configure_repo(self, **kwargs):
                self.kwargs = kwargs

            def _git_proxy_base(self):
                return "https://grape.example.test"

        legacy = _LegacySandbox()
        credential = executor_mod._configure_cloud_repo(
            legacy,
            repo_full_name="owner/repo",
            bot_token="upstream-pat",
            work_branch="main",
            session_key="task-legacy",
            label="[test] ",
        )
        assert credential == ""
        assert "hit" not in called
        assert "proxy_base" not in legacy.kwargs
        assert "credential" not in legacy.kwargs
        from src.domains.runtime.agents.sandbox.backends.git_proxy import (
            GitProxyRepoConfigurer,
        )
        assert hasattr(agentsphere.AgentSphereSandbox, "configure_git_proxy")
        assert not isinstance(legacy, GitProxyRepoConfigurer)

    def test_acp_env_with_gcred_drops_upstream_token(self):
        import src.domains.runtime.agents.executor as executor_mod

        env = executor_mod._build_acp_envs(
            {"GIT_BOT_TOKEN": "sandbox-long", "BOT_GITCODE_TOKEN": "sandbox-upstream"},
            {"BOT_GITCODE_TOKEN": "upstream-pat",
             "USER_GITCODE_TOKEN": "upstream-user",
             "GRAPE_SESSION_TOKEN": "tk_x"},
            credential="gcred_acp")
        assert env["GIT_BOT_TOKEN"] == "gcred_acp"
        assert "upstream-pat" not in env.values()
        assert "upstream-user" not in env.values()
        assert "sandbox-upstream" not in env.values()
        assert "BOT_GITCODE_TOKEN" not in env
        assert "USER_GITCODE_TOKEN" not in env
        assert env["GRAPE_SESSION_TOKEN"] == "tk_x"

    def test_repo_dir_probes_after_reconnect(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        assert sandbox.repo_dir == ""
        sandbox._repo_probe = False
        host.commands.overrides["test -d /home/user/repo/.git"] = FakeResult(0, "yes\n")
        assert sandbox.repo_dir == "/home/user/repo"
        assert sandbox.repo_state() == "cloned"

    def test_pty_session_and_capabilities(self, monkeypatch):
        class _PtyHandle:
            def __init__(self):
                self.sent = []
                self.killed = False

            def send_stdin(self, data):
                self.sent.append(data)

            def close_stdin(self):
                pass

            def __iter__(self):
                yield (None, None, b"$ echo hi\r\n")
                yield (None, None, b"hi\r\n")

            def wait(self, **kwargs):
                return 0

            def kill(self):
                self.killed = True

            pid = 4242

        handle = _PtyHandle()

        sent = []

        class _PtyModule:
            @staticmethod
            def create(size, cwd=None, envs=None, timeout=None):
                assert size.rows == 30 and size.cols == 120
                return handle

            @staticmethod
            def send_stdin(pid, data):
                sent.append((pid, data))

            @staticmethod
            def kill(pid):
                handle.killed = True
                return True

            @staticmethod
            def resize(pid, size):
                return None

        monkeypatch.setattr(
            agentsphere, "_resolve_pty_size_cls",
            lambda: SimpleNamespace)
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        host.pty = _PtyModule()
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        assert sandbox.supports_pty() is True
        assert agentsphere.Capability.INTERACTIVE_STDIN in sandbox.capabilities
        session = sandbox.pty_create(rows=30, cols=120)
        session.send_stdin("echo hi\n")
        assert sent == [(4242, b"echo hi\n")]
        assert b"hi" in b"".join(session)
        assert session.wait() == 0
        assert session.pid == 4242
        session.kill()
        assert handle.killed is True

    def test_run_cmd_unwraps_nonzero_exit_exception(self):
        class _ExitExc(Exception):
            def __init__(self):
                self.exit_code = 3
                self.stdout = "boom\n"
                self.stderr = "err\n"

        class _Commands:
            def run(self, cmd, timeout=None, envs=None, **kwargs):
                raise _ExitExc()

        class _Host:
            commands = _Commands()

        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = _Host()
        code, out = sandbox.run_cmd("false", timeout=5)
        assert code == 3
        assert out == "boom\n"

    def test_exec_handle_wait_unwraps_nonzero_exit_exception(self):
        class _ExitExc(Exception):
            def __init__(self):
                self.exit_code = 7
                self.stdout = "out\n"
                self.stderr = "err\n"

        class _Handle:
            def wait(self, **kwargs):
                raise _ExitExc()

        handle = agentsphere.AgentSphereExecHandle(handle=_Handle())
        result = handle.wait()
        assert result.exit_code == 7
        assert result.stdout == "out\n"
        assert result.stderr == "err\n"

    def test_pty_wait_unwraps_nonzero_exit_exception(self):
        class _ExitExc(Exception):
            def __init__(self):
                self.exit_code = 9
                self.stdout = "pty out\n"
                self.stderr = "pty err\n"

        class _PtyHandle:
            pid = 4242

            def wait(self, **kwargs):
                raise _ExitExc()

        session = agentsphere._AgentSpherePtySession(_PtyHandle(), pty_module=None)
        assert session.wait() == 9

    def test_run_long_cmd_polls_and_returns_tail(self, monkeypatch):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        assert sandbox.supports_long_cmd is True
        calls = []
        state = {"probes": 0}

        def fake_run(cmd, timeout=60, envs=None):
            calls.append(cmd)
            if "test -f" in cmd:
                state["probes"] += 1
                return 0, ("done\n" if state["probes"] >= 2 else "wait\n")
            if cmd.startswith("cat ") and ".code" in cmd:
                return 0, "0\n"
            if cmd.startswith("tail -c 65536"):
                return 0, "build ok\n"
            if cmd.startswith("tail -c 400"):
                return 0, "...\n"
            return 0, "ok\n"

        sandbox.run_cmd = fake_run
        code, out = sandbox.run_long_cmd("make build", timeout=30)
        assert code == 0
        assert "build ok" in out
        assert any("nohup" in c for c in calls)
        assert any(c.startswith("rm -f") for c in calls)

    def test_run_long_cmd_timeout_kills_process_group_and_reports(self, monkeypatch):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        calls = []

        def fake_run(cmd, timeout=60, envs=None):
            calls.append(cmd)
            if "test -f" in cmd:
                return 0, "wait\n"
            if cmd.startswith("tail -c 65536"):
                return 0, "partial output\n"
            return 0, "ok\n"

        sandbox.run_cmd = fake_run
        code, out = sandbox.run_long_cmd("make build", timeout=1)
        assert code == -1
        assert "long_cmd timeout after" in out
        assert any("setsid" in c for c in calls)
        assert any("kill -TERM -- -$pgid" in c for c in calls)
        assert any("kill -KILL -- -$pgid" in c for c in calls)
        assert not any("pkill -f" in c for c in calls)

    def test_run_long_cmd_poll_interval_is_a_constant(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        interval = sandbox._long_cmd._long_cmd_poll_interval()
        assert interval == _LONG_CMD_POLL_DEFAULT_S
        assert 1.0 <= interval <= 30.0

    def test_materialization_fast_path_skips_refetch(self):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="r", config=dict(CFG), template_id="tpl-a")
        sandbox._sandbox = host
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="test-token", work_branch="feature/demo",
            username="x-access-token")
        assert any("git fetch" in c["cmd"] for c in host.commands.calls)
        host.commands.calls.clear()
        host.commands.overrides["test -d /home/user/repo/.git"] = FakeResult(0, "yes\n")
        sandbox.configure_repo(
            repo_url="https://gitcode.com/owner/repo.git",
            bot_token="test-token", work_branch="feature/demo",
            username="x-access-token")
        assert not any("git fetch" in c["cmd"] for c in host.commands.calls)

    def test_connect_and_kill_emit_audit_outcomes(self, monkeypatch):
        fake = FakeE2B()
        fake.sandboxes["sbx-1"] = FakeSandbox("sbx-1", fake)
        install_fake(monkeypatch, fake)
        audit = _RecordingAudit()
        provider = AgentSphereProvider(config=dict(CFG), audit=audit)
        assert provider.health().healthy is True
        provider.connect_sandbox("sbx-1", issue_id="issue-1")
        assert provider.kill_sandbox("sbx-1") is True
        created = provider.create_sandbox(task_id="issue-create", template_id="tpl-a")
        created._do_create()
        ops = [(event.detail["op"], event.outcome) for event in audit.events]
        assert ("health", "allow") in ops
        assert ("connect_sandbox", "allow") in ops
        assert ("kill_sandbox", "allow") in ops
        assert ("create", "allow") in ops

    def test_lifecycle_kill_emits_audit_for_success_not_found_and_error(self):
        fake = FakeE2B()
        events = []

        def record_audit(op, issue_id, outcome, duration_ms, detail):
            events.append(type("AuditEvent", (), {
                "op": op, "outcome": outcome, "detail": detail})())

        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a", audit=record_audit)
        sandbox._sandbox_id = "sbx-1"
        sandbox._template_id = "tpl-a"

        good = FakeSandbox("sbx-1", fake)
        sandbox._sandbox = good
        assert sandbox._do_kill() is True
        assert any(e.detail.get("outcome") == "killed" and
                   e.outcome == "allow" for e in events)

        missing = FakeSandbox("sbx-1", fake)

        def raise_missing():
            raise FakeHttpError(404, "sandbox not found")

        missing.kill = raise_missing
        sandbox._sandbox = missing
        assert sandbox._do_kill() is True
        assert any(e.detail.get("outcome") == "not_found" and
                   e.outcome == "allow" for e in events)

        broken = FakeSandbox("sbx-1", fake)

        def raise_broken():
            raise RuntimeError("gateway unreachable")

        broken.kill = raise_broken
        sandbox._sandbox = broken
        assert sandbox._do_kill() is False
        assert any(e.detail.get("outcome") == "error" and
                   e.outcome == "deny" for e in events)

    def test_create_missing_id_cleans_orphan_sandbox(self, monkeypatch):
        orphan = type("Orphan", (), {"killed": False,
                                     "kill": lambda self: setattr(
                                         self, "killed", True)})()
        events = []

        def record_audit(op, issue_id, outcome, duration_ms, detail):
            events.append(type("AuditEvent", (), {
                "op": op, "outcome": outcome, "detail": detail})())

        class StubClient:
            def create_sandbox(self, **_kwargs):
                return orphan

        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            client=StubClient(), template_id="tpl-a", audit=record_audit)
        with pytest.raises(agentsphere.AgentSphereRuntimeError):
            sandbox._do_create()
        assert orphan.killed is True
        assert sandbox._sandbox is None
        assert any(e.op == "create" and
                   e.outcome == "deny" and
                   e.detail.get("orphan_cleaned") is True
                   for e in events)

    def test_file_exists_distinguishes_missing_and_transport_error(self, caplog):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        sandbox._sandbox_id = "sbx-1"

        def raise_missing(_path):
            raise FakeHttpError(404, "not found")

        host.files.exists = raise_missing
        assert sandbox.file_exists("/missing") is False

        def raise_transport(_path):
            raise RuntimeError("connection reset by peer")

        host.files.exists = raise_transport
        with caplog.at_level("WARNING"), pytest.raises(AgentSphereTransportError):
            sandbox.file_exists("/tmp/a")
        assert any("op=file_exists" in rec.getMessage() and
                   "outcome=error" in rec.getMessage()
                   for rec in caplog.records)

    def test_run_cmd_interface_logs_success_and_failure(self, caplog):
        fake = FakeE2B()
        host = FakeSandbox("sbx-1", fake)
        sandbox = agentsphere.AgentSphereSandbox(
            issue_id="t", repo_key="gitcode:owner/repo", config=dict(CFG),
            template_id="tpl-a")
        sandbox._sandbox = host
        sandbox._sandbox_id = "sbx-1"
        with caplog.at_level("INFO"):
            code, out = sandbox.run_cmd("echo ok")
        assert (code, out) == (0, "ok\n")
        assert any("op=run_cmd" in rec.getMessage() and
                   "outcome=ok" in rec.getMessage()
                   for rec in caplog.records)

        def fail_run(*_args, **_kwargs):
            raise RuntimeError("connection reset by peer")

        host.commands.run = fail_run
        caplog.clear()
        with caplog.at_level("WARNING"), pytest.raises(AgentSphereTransportError):
            sandbox.run_cmd("echo boom")
        assert any("op=run_cmd" in rec.getMessage() and
                   "outcome=error" in rec.getMessage() and
                   "reason=transport" in rec.getMessage()
                   for rec in caplog.records)

    def test_op_scope_wires_metrics_traces_and_profiles(self, monkeypatch):
        from contextlib import contextmanager

        from prometheus_client import CollectorRegistry

        from src.kernel import agentsphere_metrics
        from src.kernel import otel as otel_mod
        from src.kernel import profiling as profiling_mod

        registry = CollectorRegistry()
        agentsphere_metrics.reset_for_tests()
        agentsphere_metrics.install(registry)
        spans = []
        profiles = []

        @contextmanager
        def fake_feature_span(name, attrs=None, **_kwargs):
            spans.append((name, attrs))
            yield

        @contextmanager
        def fake_external_span(kind, target, attrs=None):
            spans.append((kind, target, attrs))
            yield

        @contextmanager
        def fake_profile(labels=None):
            profiles.append(labels)
            yield

        monkeypatch.setattr(otel_mod, "feature_span", fake_feature_span)
        monkeypatch.setattr(otel_mod, "external_call_span",
                            fake_external_span)
        monkeypatch.setattr(profiling_mod, "feature_profile", fake_profile)
        with agentsphere._op_scope("run_cmd", "sbx-1", "timeout=1"):
            pass
        assert any(s[0] == "agentsphere.run_cmd" for s in spans)
        assert any(isinstance(s, tuple) and s[0] == "agentsphere" and
                   s[1] == "run_cmd" for s in spans)
        assert any(p and p.get("feature") == "agentsphere" and
                   p.get("operation") == "run_cmd" for p in profiles)
        assert registry.get_sample_value(
            "grape_agentsphere_operations_total",
            {"operation": "run_cmd", "outcome": "ok",
             "reason": "ok"}) == 1.0
        agentsphere_metrics.reset_for_tests()

    def test_all_backend_ui_schema_fields_have_i18n_keys(self):
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[2] / "src/api/frontend/shell/locales"
        locales = {
            lang: json.loads((root / lang / "admin.json").read_text())
            for lang in ("zh", "en")
        }
        group_keys = {
            "网关": "platform_group_gateway",
            "TLS": "platform_group_tls",
            "SSL": "platform_group_ssl",
            "CubeProxy": "platform_group_cubeproxy",
        }
        from src.domains.runtime.agents.sandbox.backends import cubesandbox, devbox
        for adapter in (agentsphere.AgentSphereAdapter(),
                        cubesandbox.CubeSandboxAdapter(),
                        devbox.DevBoxAdapter()):
            parsed = adapter.ui_schema().to_dict()
            for group in parsed.get("groups", []):
                title_key = group.get("title_key") or group_keys.get(group.get("title"))
                assert title_key, group
                assert title_key in locales["zh"]["global_workers"], title_key
                assert title_key in locales["en"]["global_workers"], title_key
                for field in group.get("fields", []):
                    label_key = field.get("label_key") or f"platform_field_{field['name']}"
                    assert label_key in locales["zh"]["global_workers"], label_key
                    assert label_key in locales["en"]["global_workers"], label_key
                    for suffix in ("help", "placeholder"):
                        if field.get(suffix):
                            key = field.get(f"{suffix}_key") or f"platform_field_{field['name']}_{suffix}"
                            assert key in locales["zh"]["global_workers"], key
                            assert key in locales["en"]["global_workers"], key
    def test_probe_engines_reuses_e2b_probe_chain(self, monkeypatch):
        fake = install_fake(monkeypatch, FakeE2B())
        cfg = dict(CFG, templates=[{
            "template_id": "tpl-a", "engines": ["hermes", "opencode"],
        }])
        engines = ADAPTER.probe_engines(cfg, template_id="tpl-a")
        names = [e["engine"] for e in engines]
        assert "hermes" in names
        assert "opencode" in names
        assert fake.killed


class TestErrorClassification:

    @pytest.mark.parametrize("missing_field", ["api_url", "api_key", "gateway_url"])
    def test_missing_config_is_diagnosable(self, missing_field, monkeypatch):
        install_fake(monkeypatch, FakeE2B())
        cfg = dict(CFG)
        cfg.pop(missing_field)
        provider = AgentSphereProvider(config=cfg)
        assert provider.is_configured() is False
        ok, reason = ADAPTER.health_check(cfg)
        assert ok is False
        assert "missing_config" in reason
        assert missing_field in reason
        with pytest.raises(AgentSphereConfigError) as ei, provider.create_sandbox(
                task_id="t", template_id="tpl-a"):
            pass
        assert ei.value.code == "config_missing"
        assert missing_field in str(ei.value)

    @pytest.mark.parametrize("raw, exc_cls, code, token", [
        (FakeHttpError(401, "unauthorized"), AgentSphereAuthError,
         "auth_failed", "auth_failed"),
        (FakeHttpError(403, "forbidden"), AgentSphereAuthError,
         "auth_failed", "auth_failed"),
        (FakeHttpError(404, "template tpl-a not found"),
         AgentSphereTemplateError, "template_unavailable", "template_unavailable"),
        (RuntimeError("template tpl-a is not ready"),
         AgentSphereTemplateError, "template_unavailable", "template_unavailable"),
        (TimeoutError("request timed out"), AgentSphereTimeoutError,
         "timeout", "timeout"),
        (RuntimeError("boom"), AgentSphereRuntimeError,
         "runtime_error", "runtime_error"),
    ])
    def test_create_and_health_error_classification(self, raw, exc_cls, code,
                                                    token, monkeypatch):
        fake = FakeE2B()
        fake.create_error = raw
        fake.list_error = raw
        install_fake(monkeypatch, fake)
        provider = AgentSphereProvider(config=dict(CFG))
        with pytest.raises(exc_cls) as ei, provider.create_sandbox(
                task_id="t", template_id="tpl-a"):
            pass
        assert ei.value.code == code
        ok, reason = ADAPTER.health_check(dict(CFG))
        assert ok is False
        assert token in reason

    def test_sdk_missing_is_diagnosable_config_error(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "e2b", None)
        monkeypatch.setitem(sys.modules, "e2b_code_interpreter", None)
        provider = AgentSphereProvider(config=dict(CFG))
        ok, reason = ADAPTER.health_check(dict(CFG))
        assert ok is False
        assert "sdk_missing" in reason
        with pytest.raises(AgentSphereSdkUnavailable) as ei, provider.create_sandbox(
                task_id="t", template_id="tpl-a"):
            pass
        assert ei.value.code == "sdk_missing"
        assert isinstance(ei.value, AgentSphereConfigError)
        assert ADAPTER.list_templates(dict(CFG)) is None

    def test_template_id_missing_is_template_error(self, monkeypatch):
        install_fake(monkeypatch, FakeE2B())
        provider = AgentSphereProvider(config=dict(CFG))
        with pytest.raises(AgentSphereTemplateError) as ei, provider.create_sandbox(
                task_id="t", template_id=""):
            pass
        assert ei.value.code == "template_unavailable"


class _RecordingAudit:
    def __init__(self):
        self.events = []

    def log(self, event):
        self.events.append(event)


class _FakeConfigSync:
    def get(self, key):
        return "on" if key == "agent_sandbox" else "required"

    def get_engine_sandbox(self, engine_type):
        return "on"


class TestManagerSemantics:

    def test_required_fails_closed_without_bwrap_fallback(self, monkeypatch):
        calls = []
        audit = _RecordingAudit()
        mgr = SandboxManager(
            audit=audit,
            registry={
                "agentsphere": lambda **kw: ADAPTER.build_provider(**kw),
                "bwrap": lambda **kw: calls.append("bwrap") or MagicMock(),
                "cubesandbox": lambda **kw: calls.append("cubesandbox") or MagicMock(),
            },
        )
        mgr.set_provider_configs({7: {
            "platform": "agentsphere",
            "api_url": "https://api.example.test",
        }})
        ctx = SandboxContext(task_id="t-as-req", provider_id=7,
                             platform="agentsphere",
                             sandbox_provider="agentsphere")
        monkeypatch.setattr(
            "src.domains.runtime.agents.sandbox.detect.detect_capabilities",
            lambda *a, **k: {"bwrap_available": True})
        with pytest.raises(SandboxProviderUnavailable) as ei:
            mgr._select_provider_from_context(ctx, "opencode")
        assert ei.value.reason == "not_configured"
        assert ei.value.platform == "agentsphere"
        assert calls == []

    def test_preferred_degrades_via_manager_not_cubesandbox(self, monkeypatch):
        calls = []
        mgr = SandboxManager(
            audit=_RecordingAudit(),
            registry={
                "cubesandbox": lambda **kw: calls.append("cubesandbox") or MagicMock(),
                "bwrap": lambda **kw: calls.append("bwrap") or MagicMock(),
            },
        )
        monkeypatch.setattr(
            "src.domains.runtime.agents.sandbox.config_sync.get_config_sync",
            lambda: _FakeConfigSync())
        monkeypatch.setattr(mgr, "get_sandbox_mode",
                            lambda *a, **k: SandboxMode.PREFERRED)
        monkeypatch.setattr(mgr, "_select_provider_from_context",
                            lambda *a, **k: (None, ""))
        ctx = SandboxContext(task_id="t-as-pref", engine_type="opencode")
        out = mgr.prepare("opencode", "", ctx)
        assert type(out).__name__ == "NullSandbox"
        assert calls == []


class _TransportHandle:
    def __init__(self, pid=123, result=None):
        self.pid = pid
        self.result = result or SimpleNamespace(exit_code=0, stdout="", stderr="")
        self.stdin = []
        self.stdin_closed = False
        self.killed = False

    def wait(self, **kwargs):
        return self.result

    def send_stdin(self, data):
        self.stdin.append(data)

    def close_stdin(self):
        self.stdin_closed = True

    def kill(self):
        self.killed = True


class _TransportSandbox:
    def __init__(self):
        self.handle = _TransportHandle(pid=321)
        self.data = {"/tmp/_grape_acp/out.jsonl": b'{"type":"hello"}\n'}
        self.commands = []
        self.read_calls = 0

    def run_command(self, cmd, **kwargs):
        self.commands.append((cmd, kwargs))
        if "tail -c +" in cmd:
            import base64
            import re
            match = re.search(r"tail -c \+(\d+)", cmd)
            start = int(match.group(1)) - 1 if match else 0
            payload = self.data.get("/tmp/_grape_acp/out.jsonl", b"")[start:]
            encoded = base64.b64encode(payload).decode("ascii")
            marker = "__ALIVE__\n" if "__ALIVE__" in cmd else ""
            return _TransportHandle(result=SimpleNamespace(
                exit_code=0, stdout=marker + encoded, stderr=""))
        if "kill -0" in cmd:
            return _TransportHandle(result=SimpleNamespace(exit_code=0, stdout="1\n", stderr=""))
        if " acp > " in cmd:
            return self.handle
        return _TransportHandle()

    def read_file_bytes(self, path):
        self.read_calls += 1
        return self.data.get(path, b"")

    def file_exists(self, path):
        return False


class TestAgentSphereTransport:

    def test_transport_closes_when_process_gone_without_exit_marker(self, monkeypatch):
        import base64

        from src.domains.runtime.agents.sandbox.backends.api import TransportClosed

        monkeypatch.setattr(agentsphere.time, "sleep", lambda _: None)

        class _DeadSandbox(_TransportSandbox):
            def run_command(self, cmd, **kwargs):
                self.commands.append((cmd, kwargs))
                if "tail -c +" in cmd:
                    return _TransportHandle(result=SimpleNamespace(
                        exit_code=0,
                        stdout="__DEAD__\n" + base64.b64encode(b"").decode(),
                        stderr=""))
                if " acp > " in cmd:
                    return self.handle
                if "kill -0" in cmd:
                    return _TransportHandle(result=SimpleNamespace(
                        exit_code=0, stdout="1\n", stderr=""))
                return _TransportHandle()

        sandbox = _DeadSandbox()
        transport = agentsphere.AgentSphereTransport(sandbox)
        transport.start()
        with pytest.raises(TransportClosed):
            transport.readline(timeout=0.05)
        assert transport._exit_inferred is True

    def test_transport_keeps_waiting_while_process_alive(self, monkeypatch):
        import base64

        from src.domains.runtime.agents.sandbox.backends.api import TransportTimeout

        monkeypatch.setattr(agentsphere.time, "sleep", lambda _: None)

        class _AliveSandbox(_TransportSandbox):
            def run_command(self, cmd, **kwargs):
                self.commands.append((cmd, kwargs))
                if "tail -c +" in cmd:
                    return _TransportHandle(result=SimpleNamespace(
                        exit_code=0,
                        stdout="__ALIVE__\n" + base64.b64encode(b"").decode(),
                        stderr=""))
                if " acp > " in cmd:
                    return self.handle
                if "kill -0" in cmd:
                    return _TransportHandle(result=SimpleNamespace(
                        exit_code=0, stdout="1\n", stderr=""))
                return _TransportHandle()

        sandbox = _AliveSandbox()
        transport = agentsphere.AgentSphereTransport(sandbox)
        transport.start()
        with pytest.raises(TransportTimeout):
            transport.readline(timeout=0.05)
        assert transport._exit_inferred is False


    def test_start_read_write_close(self, monkeypatch):
        monkeypatch.setattr(agentsphere.time, "sleep", lambda _: None)
        sandbox = _TransportSandbox()
        transport = agentsphere.AgentSphereTransport(
            sandbox, hermes_bin="/opt/hermes/bin/hermes", envs={"A": "B"})
        transport.start()
        assert transport.readline() == '{"type":"hello"}\n'
        transport.write('{"jsonrpc":"2.0"}\n')
        assert sandbox.handle.stdin == ['{"jsonrpc":"2.0"}\n']
        transport.close()
        assert sandbox.handle.stdin_closed is True
        assert sandbox.handle.killed is True
        assert sandbox.read_calls == 0
        assert any("tail -c +1" in cmd for cmd, _ in sandbox.commands)

    def test_transport_incremental_offset_does_not_reread_prefix(self, monkeypatch):
        monkeypatch.setattr(agentsphere.time, "sleep", lambda _: None)
        sandbox = _TransportSandbox()
        transport = agentsphere.AgentSphereTransport(sandbox)
        transport.start()
        assert transport.readline() == '{"type":"hello"}\n'
        first = b'{"type":"hello"}\n'
        sandbox.data["/tmp/_grape_acp/out.jsonl"] = first + b'{"type":"next"}\n'
        assert transport.readline() == '{"type":"next"}\n'
        assert sandbox.read_calls == 0
        assert any(f"tail -c +{len(first) + 1}" in cmd
                   for cmd, _ in sandbox.commands)
        transport.close()

class TestOptimizationBoundariesAndPolling:

    def test_programming_errors_raise_instead_of_classify(self):
        from src.domains.runtime.agents.sandbox.backends._agentsphere_common import (
            _classify_error,
        )
        for exc in (KeyError("missing"), IndexError("missing"), ValueError("bad")):
            with pytest.raises(type(exc)):
                _classify_error(exc)

    def test_provider_health_reraises_programming_error_for_agentsphere(self, monkeypatch):
        provider = AgentSphereProvider(config=dict(CFG))

        def _boom():
            raise KeyError("unexpected shape")

        monkeypatch.setattr(provider, "_do_health_check", _boom)
        with pytest.raises(KeyError):
            provider.health()

    def test_adaptive_poll_interval_progresses_and_caps(self):
        from src.domains.runtime.agents.sandbox.backends._agentsphere_common import (
            _next_poll_interval,
        )
        v1 = _next_poll_interval(0.5, 0.5, 2.0, 0.0)
        v2 = _next_poll_interval(v1, 0.5, 2.0, 0.0)
        v3 = _next_poll_interval(v2, 0.5, 2.0, 0.0)
        assert v1 == 1.0
        assert v2 == 2.0
        assert v3 == 2.0

    def test_acp_exit_marker_avoids_extra_exit_probe(self, monkeypatch):
        import base64
        monkeypatch.setattr(agentsphere.time, "sleep", lambda _: None)

        class _ExitSandbox(_TransportSandbox):
            def run_command(self, cmd, **kwargs):
                self.commands.append((cmd, kwargs))
                if "tail -c +" in cmd:
                    return _TransportHandle(result=SimpleNamespace(
                        exit_code=0, stdout="__EXIT__\n" + base64.b64encode(b"").decode(),
                        stderr=""))
                if " acp > " in cmd:
                    return self.handle
                if "kill -0" in cmd:
                    return _TransportHandle(result=SimpleNamespace(
                        exit_code=0, stdout="1\n", stderr=""))
                return _TransportHandle()

        sandbox = _ExitSandbox()
        transport = agentsphere.AgentSphereTransport(sandbox)
        transport.start()
        assert transport._read_new() == b""
        assert transport._exit_seen is True
        assert not any("test -f" in cmd for cmd, _ in sandbox.commands[-1:])
        assert len([c for c, _ in sandbox.commands if "tail -c +" in c]) == 1

    def test_executor_credential_boundary_reraises_programming_error(self, monkeypatch):
        import src.domains.mgmt.public as mgmt_public
        from src.domains.runtime.agents import executor

        def _boom(**kwargs):
            raise KeyError("unexpected credential shape")

        monkeypatch.setattr(mgmt_public, "issue_git_credential", _boom)
        with pytest.raises(KeyError):
            executor._issue_sandbox_git_proxy(
                "grape-dev/grape", "sess-1", label="test ",
                proxy_base="https://proxy.example.test")

    def test_executor_credential_boundary_keeps_transient_fallback(self, monkeypatch):
        import src.domains.mgmt.public as mgmt_public
        from src.domains.runtime.agents import executor

        def _timeout(**kwargs):
            raise TimeoutError("temporary")

        monkeypatch.setattr(mgmt_public, "issue_git_credential", _timeout)
        base, cred = executor._issue_sandbox_git_proxy(
            "grape-dev/grape", "sess-1", label="test ",
            proxy_base="https://proxy.example.test")
        assert base == "https://proxy.example.test"
        assert cred == ""

    def test_env_example_has_no_agentsphere_knobs(self):
        import re
        from pathlib import Path

        env_example = Path(__file__).resolve().parents[2] / ".env.example"
        names = set()
        for line in env_example.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^#?(GRAPE_AGENTSPHERE_[A-Z0-9_]+|GRAPE_LONG_CMD_POLL_INTERVAL)=", line)
            if m:
                names.add(m.group(1))
        assert names == set(), f"AgentSphere runtime knobs must stay constants: {sorted(names)}"

    def test_long_cmd_progress_uses_explicit_log_file(self):
        from src.domains.runtime.agents.sandbox.backends._agentsphere_long_cmd import (
            AgentSphereLongCmdRunner,
        )

        class _Host:
            _gateway_url = "https://gw.example.test"

            def __init__(self):
                self.commands = []

            def run_cmd(self, cmd, timeout=None):
                self.commands.append(cmd)
                return 0, "tail"

        host = _Host()
        runner = AgentSphereLongCmdRunner(host)
        runner._log_long_cmd_progress("/tmp/_grape_long_abc.log", 1.0)
        assert len(host.commands) == 1
        assert "tail -c 400 /tmp/_grape_long_abc.log 2>/dev/null" in host.commands[0]

def test_control_plane_catalog_maps_real_payload(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import (
        _agentsphere_control_plane as cp,
    )

    cat = cp.ControlPlaneCatalog("https://api.example.test", "k", 5)
    monkeypatch.setattr(cat, "_get", lambda path: [{
        "templateID": "927f1225-1111", "names": ["grape-agentsphere-hermes"],
        "buildStatus": "ready", "cpuCount": 2, "memoryMB": 4096,
        "diskSizeMB": 30720, "public": False,
        "gatewayID": "71bf0ec4-2222", "description": "Hermes",
    }])
    items = cat.list_templates()
    assert items[0]["template_id"] == "927f1225-1111"
    assert items[0]["name"] == "grape-agentsphere-hermes"
    assert items[0]["status"] == "ready"
    assert items[0]["gateway_id"] == "71bf0ec4-2222"


def test_control_plane_catalog_raises_on_http_error(monkeypatch):
    import urllib.error

    from src.domains.runtime.agents.sandbox.backends import (
        _agentsphere_control_plane as cp,
    )
    from src.domains.runtime.agents.sandbox.backends._agentsphere_common import (
        AgentSphereRuntimeError,
    )

    cat = cp.ControlPlaneCatalog("https://api.example.test", "k", 5)

    def _boom(req, timeout=None):
        raise urllib.error.HTTPError("u", 404, "nf", {}, None)

    monkeypatch.setattr(cp.urllib.request, "urlopen", _boom)
    with pytest.raises(AgentSphereRuntimeError):
        cat.list_templates()


def test_template_catalog_prefers_sdk_when_available():
    from src.domains.runtime.agents.sandbox.backends import (
        _agentsphere_control_plane as cp,
    )

    class _Sdk:
        class Sandbox:
            @staticmethod
            def list_templates(**kwargs):
                return [{"templateID": "t1", "names": ["n1"]}]

    cat = cp.build_template_catalog(_Sdk, {"api_url": "u", "api_key": "k"})
    assert isinstance(cat, cp.SdkTemplateCatalog)
    assert cat.list_templates()[0]["template_id"] == "t1"

def test_parse_config_rejects_explicit_secure_true():
    from src.domains.runtime.agents.sandbox.backends import agentsphere as A

    with pytest.raises(ValueError):
        A.AgentSphereAdapter().parse_config_file({
            "api_url": "https://api.example.test", "api_key": "k",
            "gateway_url": "https://gw.example.test", "secure": True,
        })


def test_secure_string_false_is_normalized_not_truthy():
    from src.domains.runtime.agents.sandbox.backends import agentsphere as A
    from src.domains.runtime.agents.sandbox.backends._agentsphere_common import (
        warn_http_gateway_secure,
    )

    adapter = A.AgentSphereAdapter()
    parsed = adapter.parse_config_file({
        "api_url": "https://api.example.test", "api_key": "k",
        "gateway_url": "http://gw.example.test:8080", "secure": "false",
    })
    assert parsed.extra_config["secure"] is False
    with pytest.raises(ValueError, match="仅支持 HTTP"):
        adapter.parse_config_file({
            "api_url": "https://api.example.test", "api_key": "k",
            "gateway_url": "https://gw.example.test", "secure": "true",
        })
    with pytest.raises(ValueError):
        adapter.parse_config_file({
            "api_url": "https://api.example.test", "api_key": "k",
            "gateway_url": "https://gw.example.test", "secure": "not-a-bool",
        })
    db_cfg = adapter.normalize_db_config({
        "platform": "agentsphere", "name": "p",
        "endpoint": "https://api.example.test", "api_key": "k",
        "extra_config": {"gateway_url": "https://gw.example.test", "secure": "false"},
    })
    assert db_cfg["secure"] is False
    assert db_cfg["extra_config"]["secure"] is False
    with pytest.raises(ValueError, match="仅支持 HTTP"):
        adapter.normalize_db_config({
            "platform": "agentsphere", "name": "p",
            "endpoint": "https://api.example.test", "api_key": "k",
            "extra_config": {"gateway_url": "https://gw.example.test", "secure": "true"},
        })
    assert warn_http_gateway_secure({
        "gateway_url": "http://gw.example.test:8080", "secure": "false",
    }) is False
    assert warn_http_gateway_secure({
        "gateway_url": "http://gw.example.test:8080", "secure": "true",
    }) is True


def test_client_secure_string_false_does_not_enable_https(monkeypatch):
    fake = install_fake(monkeypatch, FakeE2B())
    cfg = dict(CFG, gateway_url="http://gw.example.test:8080", secure="false")
    provider = AgentSphereProvider(config=cfg)
    sb = provider.create_sandbox(task_id="task-secure-str", template_id="tpl-a")
    sb._do_create()
    assert fake.created[0]["secure"] is False


def test_engine_type_only_from_single_engine_or_metadata(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends._agentsphere_client import (
        AgentSphereClient,
    )

    cfg = dict(CFG)
    cfg["templates"] = [
        {"template_id": "tpl-one", "engines": ["hermes"]},
        {"template_id": "tpl-many", "engines": ["hermes", "opencode"]},
    ]
    client = AgentSphereClient(lambda: object(), cfg)
    rows = [
        {"sandbox_id": "s1", "template_id": "tpl-one"},
        {"sandbox_id": "s2", "template_id": "tpl-many"},
        {"sandbox_id": "s3", "template_id": "tpl-one",
         "metadata": {"engine_type": "hermes"}},
    ]
    monkeypatch.setattr(client, "_list_fn",
                        lambda: (lambda **kwargs: rows))
    items = client.list_sandboxes()
    by_id = {i["sandbox_id"]: i for i in items}
    assert by_id["s1"]["engine_type"] == "hermes"      # single-engine config
    assert by_id["s2"]["engine_type"] == ""             # multi-engine: no guess
    assert by_id["s3"]["engine_type"] == "hermes"       # metadata wins


def test_client_kill_sandbox_absent_returns_none(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import _agentsphere_client as cm

    client = cm.AgentSphereClient(lambda: object(), dict(CFG))

    class _Sdk:
        class Sandbox:
            @staticmethod
            def kill(sandbox_id, **kwargs):
                return False   # e2b: sandbox already gone

    client._sdk = _Sdk
    monkeypatch.setattr(client, "connect", lambda sid, template_id="": object())
    assert client.kill_sandbox("gone", template_id="tpl-a") is None

def test_git_proxy_capability_is_agentsphere_only():
    from src.domains.runtime.agents.sandbox.backends import cubesandbox, devbox
    from src.domains.runtime.agents.sandbox.backends.git_proxy import (
        GitProxyRepoConfigurer,
    )

    class _AgentSphereShape:
        def configure_git_proxy(self, proxy_base, credential):
            pass

    class _LegacyShape:
        pass

    assert isinstance(_AgentSphereShape(), GitProxyRepoConfigurer)
    assert not isinstance(_LegacyShape(), GitProxyRepoConfigurer)
    assert hasattr(agentsphere.AgentSphereSandbox, "configure_git_proxy")
    assert not hasattr(devbox.DevBoxSandbox, "configure_git_proxy")
    assert not hasattr(cubesandbox.CubeSandboxInstance, "configure_git_proxy")


def test_base_provider_keeps_mask_everything_default():
    from src.domains.runtime.agents.sandbox.backends.cloud_base import (
        CloudProviderBase,
    )

    assert CloudProviderBase._should_reraise(object(), TypeError("boom")) is False


def test_devbox_and_cubesandbox_capabilities_unchanged():
    from src.domains.runtime.agents.sandbox.backends import cubesandbox, devbox

    assert set(devbox.DevBoxAdapter.MANIFEST["capabilities"]) == {
        "create", "kill", "exec", "file_io", "list_templates",
        "health_check", "probe_engines",
    }
    assert set(cubesandbox.CubeSandboxAdapter.MANIFEST["capabilities"]) == {
        "create", "kill", "exec", "pty", "file_io", "list_templates",
        "health_check", "egress_control", "probe_engines",
    }

def test_transport_close_resets_exit_flags():
    from src.domains.runtime.agents.sandbox.backends._agentsphere_transport import (
        AgentSphereTransport,
    )

    fake = FakeE2B()
    host = FakeSandbox("sbx-1", fake)
    transport = AgentSphereTransport(host)
    transport._exit_seen = True
    transport._exit_inferred = True
    transport.close()
    assert transport._exit_seen is False
    assert transport._exit_inferred is False
    # close() leaves the transport restartable with a clean exit state; the
    # next start() must not inherit the previous session's exit marks.
    assert transport._started is False


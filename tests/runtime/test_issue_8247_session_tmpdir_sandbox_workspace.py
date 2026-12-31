import os
import shutil
import tempfile

import pytest

from src.domains.runtime.engine import os_adapter
from src.domains.runtime.engine import session_tmpdir as st


@pytest.fixture
def real_tmp_base():
    base = tempfile.mkdtemp(prefix="grape-8247-")
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(autouse=True)
def _sandbox_default(monkeypatch):
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)


@pytest.fixture(autouse=True)
def _ignore_harness_tmpdir_as_sandbox_tmpfs(monkeypatch):
    # 本套 tmp base 位于 TMPDIR 下，显式开启沙箱后会被 tmpfs 启发式误判；
    # tmpfs 回退行为由 6285 套单独守护，这里只验证工作区约束。
    monkeypatch.setattr(st, "_sandbox_tmpfs_nonpersistent", lambda path, env=None: False)


def _workspace_and_outer(base, name):
    workspace = os.path.join(base, name, "worktree")
    outer = os.path.join(base, name, "outer-temp")
    os.makedirs(workspace)
    os.makedirs(outer)
    return workspace, outer


def _sandbox_env(outer, task_id):
    env = st.inject_session_tmpdir_env({}, task_id, root=outer)
    env[st.ENV_ENGINE] = "hermes"
    return env


def test_declared_tmpdir_outside_workspace_falls_back_under_sandbox(real_tmp_base, monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    workspace, outer = _workspace_and_outer(real_tmp_base, "a")
    env = _sandbox_env(outer, "t_8247")
    out = st.ensure_session_tmpdir(env, "t_8247", workspace=workspace)

    expected = os.path.join(workspace, ".tmp", st._safe_name("t_8247"))
    assert out[st.ENV_TASK_TMPDIR] == expected
    assert out[st.ENV_SESSION_DIR] == expected
    assert out[st.ENV_SCOPE] == "workspace"
    assert out[st.ENV_FALLBACK] == "1"
    assert os.path.isdir(expected)


def test_workspace_fallback_holds_across_calls_under_sandbox(real_tmp_base, monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    workspace, outer = _workspace_and_outer(real_tmp_base, "b")
    first = st.ensure_session_tmpdir(
        _sandbox_env(outer, "t_8247b"), "t_8247b", workspace=workspace)
    second = st.ensure_session_tmpdir(
        _sandbox_env(outer, "t_8247b"), "t_8247b", workspace=workspace)
    assert second[st.ENV_TASK_TMPDIR] == first[st.ENV_TASK_TMPDIR]
    assert second[st.ENV_SCOPE] == "workspace"


def test_declared_tmpdir_inside_workspace_stays_declared_under_sandbox(real_tmp_base, monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    workspace = os.path.join(real_tmp_base, "c", "worktree")
    os.makedirs(workspace)
    env = _sandbox_env(workspace, "t_8247c")
    declared = env[st.ENV_TASK_TMPDIR]
    out = st.ensure_session_tmpdir(env, "t_8247c", workspace=workspace)
    assert out[st.ENV_TASK_TMPDIR] == declared
    assert out[st.ENV_SCOPE] == "declared"
    assert out[st.ENV_FALLBACK] == "0"


def test_workspace_tmp_unavailable_under_sandbox_refuses_outside_fallback(real_tmp_base, monkeypatch):
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    workspace, outer = _workspace_and_outer(real_tmp_base, "d")
    env = _sandbox_env(outer, "t_8247d")
    ws_tmp_root = os.path.abspath(os.path.join(workspace, ".tmp"))
    real_try_prepare = st._try_prepare

    def _prepare(path, **kwargs):
        if os.path.abspath(str(path)).startswith(ws_tmp_root):
            return False
        return real_try_prepare(path, **kwargs)

    events = []
    real_emit = st._emit_tmpdir_event

    def _emit(event, **kwargs):
        events.append((event, kwargs))
        return real_emit(event, **kwargs)

    monkeypatch.setattr(st, "_try_prepare", _prepare)
    monkeypatch.setattr(st, "_emit_tmpdir_event", _emit)

    with pytest.raises(st.SessionTmpdirFallbackError) as excinfo:
        st.ensure_session_tmpdir(env, "t_8247d", workspace=workspace)
    assert excinfo.value.reason == st.FAILURE_FALLBACK_FAILED
    assert any(event == "unavailable" for event, _ in events)
    assert all(outer not in str(kwargs.get("new", "")) for _, kwargs in events)


def test_outside_workspace_windows_case_variants(monkeypatch):
    monkeypatch.setattr(os_adapter, "_IS_WINDOWS", True)
    assert st._outside_workspace(r"C:\Work\Repo\.tmp\t", r"c:\work\repo") is False
    assert st._outside_workspace(r"C:\Work\Repo2", r"c:\work\repo") is True


class _StubConfigSync:
    def __init__(self, val):
        self.val = val
        self.engines = []

    def get_engine_sandbox(self, engine_type):
        self.engines.append(engine_type)
        return self.val


def test_sandbox_on_empty_engine_falls_back_to_configsync_global_default(monkeypatch):
    from src.domains.runtime.agents.sandbox import config_sync as cs

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    monkeypatch.delenv(st.ENV_ENGINE, raising=False)
    on_stub = _StubConfigSync("on")
    monkeypatch.setattr(cs, "get_config_sync", lambda: on_stub)
    assert st._sandbox_on({}) is True
    assert on_stub.engines == [""]

    off_stub = _StubConfigSync("off")
    monkeypatch.setattr(cs, "get_config_sync", lambda: off_stub)
    assert st._sandbox_on({st.ENV_ENGINE: ""}) is False
    assert off_stub.engines == [""]


def test_empty_engine_global_default_on_confines_declared_tmpdir(real_tmp_base, monkeypatch):
    from src.domains.runtime.agents.sandbox import config_sync as cs

    monkeypatch.delenv(st.ENV_ENGINE, raising=False)
    monkeypatch.setattr(cs, "get_config_sync", lambda: _StubConfigSync("on"))
    workspace, outer = _workspace_and_outer(real_tmp_base, "e")
    env = st.inject_session_tmpdir_env({}, "t_8247e", root=outer)
    assert st.ENV_ENGINE not in env

    out = st.ensure_session_tmpdir(env, "t_8247e", workspace=workspace)

    expected = os.path.join(workspace, ".tmp", st._safe_name("t_8247e"))
    assert out[st.ENV_TASK_TMPDIR] == expected
    assert out[st.ENV_SCOPE] == "workspace"


def test_sandbox_criterion_exception_fails_closed(real_tmp_base, monkeypatch, caplog):
    import logging
    from src.domains.runtime.agents.sandbox import config_sync as cs

    caplog.set_level(logging.WARNING)
    envc = _sandbox_env(os.path.join(real_tmp_base, "unused"), "t_8247_exc")

    def _boom(_engine):
        raise RuntimeError("criterion backend down")

    monkeypatch.setattr(cs, "sandbox_enabled_for", _boom)
    assert st._sandbox_on(envc) is True
    assert any("sandbox criterion lookup failed" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)

    workspace, outer = _workspace_and_outer(real_tmp_base, "f")
    env = _sandbox_env(outer, "t_8247f")
    out = st.ensure_session_tmpdir(env, "t_8247f", workspace=workspace)
    expected = os.path.join(workspace, ".tmp", st._safe_name("t_8247f"))
    assert out[st.ENV_TASK_TMPDIR] == expected
    assert out[st.ENV_SCOPE] == "workspace"


def test_bwrap_sandbox_lookup_exception_fails_closed(monkeypatch, caplog):
    import logging
    from src.domains.runtime.agents.sandbox import config_sync as cs

    caplog.set_level(logging.WARNING)

    def _boom(_engine=""):
        raise RuntimeError("bwrap lookup down")

    monkeypatch.setattr(cs, "bwrap_sandbox_enabled", _boom)
    assert st._bwrap_sandbox_on() is True
    assert any("bwrap sandbox lookup failed" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)


def test_bwrap_sandbox_flag_import_exception_fails_closed(monkeypatch, caplog):
    import logging
    from src.domains.runtime.agents.sandbox import config_sync as cs

    caplog.set_level(logging.WARNING)
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)

    def _boom(_engine=""):
        raise ImportError("sandbox flag import failed")

    monkeypatch.setattr(cs, "sandbox_enabled_for", _boom)

    assert cs.bwrap_sandbox_enabled() is True
    assert any("bwrap sandbox flag lookup failed" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)


def test_bwrap_sandbox_default_matches_configsync_single_judge(monkeypatch):
    from src.domains.runtime.agents.sandbox import config_sync as cs

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    assert cs.bwrap_sandbox_enabled() is cs.sandbox_enabled_for()
    assert cs.bwrap_sandbox_enabled() is False


def test_outside_workspace_resolution_failure_fails_closed(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.WARNING)

    def _boom(_path):
        raise OSError("realpath exploded")

    monkeypatch.setattr(st.os.path, "realpath", _boom)
    assert st._outside_workspace("/tmp/some/dir", "/tmp/workspace") is True
    assert any("workspace path compare failed" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)


def test_compat_sandbox_enabled_matches_configsync_judge(monkeypatch):
    from src.domains.runtime.agents.sandbox import _compat_module as cm
    from src.domains.runtime.agents.sandbox import config_sync as cs

    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    assert cm.sandbox_enabled() is cs.sandbox_enabled_for()
    assert cm.sandbox_enabled() is False
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    assert cm.sandbox_enabled() is True
    assert cm.sandbox_enabled() is cs.sandbox_enabled_for()
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")
    assert cm.sandbox_enabled() is False
    assert cs.sandbox_enabled_for() is False


class _MatrixConfigSync:
    def __init__(self, global_val, overrides):
        self.global_val = global_val
        self.overrides = overrides
        self.engines = []

    def get_engine_sandbox(self, engine_type):
        self.engines.append(engine_type)
        return self.overrides.get(engine_type, self.global_val)


@pytest.mark.parametrize("env_val,global_val,override_val,expected", [
    (None, "off", "on", True),
    (None, "on", "off", False),
    (None, "on", "on", True),
    (None, "off", "off", False),
    ("on", "on", "off", True),
    ("on", "off", "off", True),
    ("off", "on", "on", False),
    ("off", "off", "on", False),
])
def test_sandbox_criterion_matrix_engine_override(
        env_val, global_val, override_val, expected, tmp_path, monkeypatch):
    from src.domains.runtime.agents.sandbox import _compat_module as cm
    from src.domains.runtime.agents.sandbox import config_sync as cs
    import src.domains.runtime.agents.sandbox as sbx

    if env_val is None:
        monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("GRAPE_AGENT_SANDBOX", env_val)
    stub = _MatrixConfigSync(global_val, {"atomcode": override_val})
    monkeypatch.setattr(cs, "get_config_sync", lambda: stub)
    monkeypatch.setattr(cm, "_bwrap_bin", lambda: "/usr/bin/bwrap")

    assert cs.sandbox_enabled_for("atomcode") is expected
    assert cs.bwrap_sandbox_enabled("atomcode") is expected
    assert cm.sandbox_enabled("atomcode") is expected
    assert sbx.sandbox_enabled("atomcode") is expected
    env = {st.ENV_ENGINE: "atomcode"}
    assert st._sandbox_on(env) is expected
    assert st._bwrap_sandbox_on(env) is expected
    assert (sbx.build_bwrap_cmd(str(tmp_path), "atomcode") is not None) is expected
    assert all(eng in ("", "atomcode") for eng in stub.engines)
    if env_val is None:
        assert stub.engines.count("atomcode") >= 5


@pytest.mark.parametrize("cloud_env", [
    {"GRAPE_RUNTIME_MODE": "cloud_worker"},
    {"CLOUD_WORKER_PROVIDER": "e2b"},
], ids=["runtime_mode_cloud_worker", "provider_e2b"])
def test_configsync_cloud_worker_defaults_agent_sandbox_on(cloud_env, monkeypatch):
    from src.domains.runtime.agents.sandbox import config_sync as cs
    from src.domains.runtime.agents.sandbox.manager import SandboxManager

    monkeypatch.delenv("GRAPE_RUNTIME_MODE", raising=False)
    monkeypatch.delenv("CLOUD_WORKER_PROVIDER", raising=False)
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    monkeypatch.delenv("WORKER_MODE", raising=False)
    for key, value in cloud_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("RUNTIME_SERVER_URL", "http://192.0.2.10:8080")

    fresh = cs.ConfigSync()
    assert fresh.get("agent_sandbox") == "on"
    assert fresh.get_engine_sandbox("opencode") == "on"
    monkeypatch.setattr(cs, "get_config_sync", lambda: fresh)
    assert cs.sandbox_enabled_for("opencode") is True
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")
    assert fresh.get("agent_sandbox") == "on"
    assert fresh.get_engine_sandbox("opencode") == "on"
    assert cs.sandbox_enabled_for("opencode") is True
    assert fresh.apply_remote({"agent_sandbox": "off", "sandbox_mode": "required"}, 1) is True
    assert fresh.get("agent_sandbox") == "on"
    assert fresh.get_engine_sandbox("opencode") == "on"
    assert cs.sandbox_enabled_for("opencode") is True
    mgr = SandboxManager(registry={})
    assert mgr.get_sandbox_mode("opencode", 1).value == "required"


def test_configsync_main_service_defaults_off_but_env_on_wins(monkeypatch):
    from src.domains.runtime.agents.sandbox import config_sync as cs

    monkeypatch.delenv("GRAPE_RUNTIME_MODE", raising=False)
    monkeypatch.delenv("CLOUD_WORKER_PROVIDER", raising=False)
    monkeypatch.delenv("GRAPE_AGENT_SANDBOX", raising=False)
    fresh = cs.ConfigSync()
    assert fresh.get("agent_sandbox") == "off"
    assert fresh.get_engine_sandbox("opencode") == "off"

    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "on")
    assert fresh.get("agent_sandbox") == "on"
    assert fresh.get_engine_sandbox("opencode") == "on"
    monkeypatch.setenv("GRAPE_AGENT_SANDBOX", "off")
    assert fresh.get("agent_sandbox") == "off"
    assert fresh.get_engine_sandbox("opencode") == "off"

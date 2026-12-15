"""Issue #6562：认证就绪信号与执行模式无关，且只在凭据可信时由唯一发布点发布。

回归背景：env 直注入模式用 `GRAPE_SESSION_TOKEN` 表达已认证；worker/aishell
（dsh）模式把 token 落成 0600 文件后只暴露 `GRAPE_AUTH_FILE`，子进程里
`GRAPE_SESSION_TOKEN` 被 scrub。按单一变量名判断「已认证」的消费者在 worker
模式拿到空值 → 误判未认证 → 中止任务。装配层统一输出非敏感 `GRAPE_AUTH_READY=1`：

  · 发布点唯一（``_publish_auth_ready``）：契约层不推导，入口层在凭据就绪后发布；
  · 文件通道只认 ``prepare_env`` 的**返回值**，不回读 env——失败时不把 ambient/
    上一任务残留的合规文件当凭据；
  · 可信判据：命名 `.grape-sess-*.tok`（兼容旧 fallback `grape-sess-*.tok`）、
    0600、owner 可读、非空、位于 cwd 或系统临时目录；
  · 直连模式只认本任务 token，并撤销 ambient `GRAPE_AUTH_FILE`；
  · 预置的 READY 一律撤销后重算；无凭据不设置（不输出 0/false）；
  · 测试自带 ambient 隔离，不依赖执行机环境。
"""
import os
import tempfile

import pytest

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.agents.aishell_acp import AishellDshACPBackend
from src.domains.runtime.engine import task_env_file as tef
from src.domains.runtime.agents.executor import (
    _apply_runtime_env_contract,
    _build_acp_envs,
    _publish_auth_ready,
    is_acp_context_env,
)

_AUTH_KEYS = ("GRAPE_AUTH_FILE", "GRAPE_AUTH_READY", "GRAPE_SESSION_TOKEN")


@pytest.fixture(autouse=True)
def _clean_ambient_auth_env(monkeypatch):
    """执行机自身若带认证 env，会污染本套件断言；统一剥离。"""
    for key in _AUTH_KEYS:
        monkeypatch.delenv(key, raising=False)


def _make_auth_file(cwd, name=".grape-sess-a1.tok", mode=0o600, content="tk_worker"):
    path = cwd / name
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_contract_does_not_derive_ready():
    """契约层不再推导就绪标记：判据唯一化，避免三处实现语义分叉。"""
    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    _apply_runtime_env_contract(env, event_type="a2a_event", account="XOcto")
    assert "GRAPE_AUTH_READY" not in env
    assert env["GRAPE_SESSION_TOKEN"] == "tk_direct"


def test_publish_ready_direct_mode_from_session_token():
    """直连模式：只认本任务 GRAPE_SESSION_TOKEN。"""
    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    assert _publish_auth_ready(env, file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"
    assert env["GRAPE_SESSION_TOKEN"] == "tk_direct"


def test_publish_direct_mode_drops_ambient_auth_file(tmp_path):
    """直连 + ambient AUTH_FILE + 有效 token：READY=1 且旧文件被撤销。"""
    env = {"GRAPE_SESSION_TOKEN": "tk_direct", "GRAPE_AUTH_FILE": "/tmp/stale.tok"}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"
    assert "GRAPE_AUTH_FILE" not in env


def test_publish_ready_file_channel_accepts_task_credential_file(tmp_path):
    """文件通道：prepare_env 返回值合规才置位，并下发该路径。"""
    auth = _make_auth_file(tmp_path)
    env = {}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=str(auth)) is True
    assert env["GRAPE_AUTH_READY"] == "1"
    assert env["GRAPE_AUTH_FILE"] == str(auth)


def test_publish_file_channel_rejects_ambient_stale_file(tmp_path):
    """prepare_env 未返回值（失败）+ env 里有合规残留文件 → 不得假就绪。"""
    stale = _make_auth_file(tmp_path, name=".grape-sess-stale.tok")
    env = {"GRAPE_AUTH_FILE": str(stale)}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=None) is False
    assert "GRAPE_AUTH_READY" not in env
    assert "GRAPE_AUTH_FILE" not in env


def test_publish_ready_file_channel_rejects_arbitrary_existing_file(tmp_path):
    """任意存在的文件（/etc/passwd、错误命名）不算凭据通道。"""
    env = {}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file="/etc/passwd") is False
    assert "GRAPE_AUTH_READY" not in env

    wrong_name = _make_auth_file(tmp_path, name="sess.tok")
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=str(wrong_name)) is False


def test_publish_ready_file_channel_rejects_group_readable(tmp_path):
    """0600 之外的权限（组/其他可读）不认。"""
    auth = _make_auth_file(tmp_path, mode=0o644)
    env = {}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                               auth_file=str(auth)) is False


def test_publish_ready_file_channel_rejects_unreadable_and_empty(tmp_path):
    """owner 不可读（0000）与零字节文件都不是可用凭据。"""
    unreadable = _make_auth_file(tmp_path, name=".grape-sess-none.tok", mode=0o000)
    assert ex._auth_file_usable(str(unreadable), str(tmp_path)) is False

    empty = _make_auth_file(tmp_path, name=".grape-sess-empty.tok", content="")
    assert ex._auth_file_usable(str(empty), str(tmp_path)) is False


def test_publish_ready_file_channel_rejects_outside_cwd_and_tmp(tmp_path):
    """既不在任务 cwd 也不在系统临时目录下的同名文件不认。"""
    outside = os.path.join(os.path.expanduser("~"), ".grape-sess-outside.tok")
    with open(outside, "w", encoding="utf-8") as fh:
        fh.write("tk_outside")
    os.chmod(outside, 0o600)
    try:
        assert ex._auth_file_usable(outside, str(tmp_path)) is False
    finally:
        os.unlink(outside)


def test_publish_ready_accepts_tmp_fallback_and_legacy_name():
    """cwd 不可写时 prepare_env 落 /tmp：新前缀与旧无点前缀都应被接受。"""
    fd, dotted = tempfile.mkstemp(prefix=".grape-sess-", suffix=".tok",
                                  dir=tempfile.gettempdir())
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("tk_tmp")
    os.chmod(dotted, 0o600)
    fd2, legacy = tempfile.mkstemp(prefix="grape-sess-", suffix=".tok",
                                   dir=tempfile.gettempdir())
    with os.fdopen(fd2, "w", encoding="utf-8") as fh:
        fh.write("tk_legacy")
    os.chmod(legacy, 0o600)
    try:
        assert ex._auth_file_usable(dotted, "") is True
        env = {}
        assert _publish_auth_ready(env, cwd="", file_channel=True,
                                   auth_file=dotted) is True
        assert env["GRAPE_AUTH_FILE"] == dotted
        assert ex._auth_file_usable(legacy, "/nonexistent-task-cwd") is True
    finally:
        os.unlink(dotted)
        os.unlink(legacy)


def test_publish_ready_strips_preset_value_without_credentials(tmp_path):
    """父进程/任务 env 预置 READY 不得保留：先撤销再按凭据重算。"""
    env = {"GRAPE_AUTH_READY": "1"}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=False) is False
    assert "GRAPE_AUTH_READY" not in env

    env = {"GRAPE_AUTH_READY": "1", "GRAPE_SESSION_TOKEN": "tk_direct"}
    assert _publish_auth_ready(env, file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"


def test_publish_ready_no_marker_without_credentials(tmp_path):
    """两种凭据都不存在（含悬空 GRAPE_AUTH_FILE）→ 不设置，不输出 0/false。"""
    env = {"GRAPE_AUTH_FILE": str(tmp_path / "missing.tok")}
    assert _publish_auth_ready(env, cwd=str(tmp_path), file_channel=True) is False
    assert "GRAPE_AUTH_READY" not in env


def test_aishell_prepare_env_writes_auth_file(tmp_path):
    """worker/aishell 模式：token 落盘并下发 GRAPE_AUTH_FILE；就绪由装配层统一发布。"""
    env = {"GRAPE_SESSION_TOKEN": "tk_worker"}
    auth = AishellDshACPBackend().prepare_env(env, cwd=str(tmp_path))
    assert auth and env["GRAPE_AUTH_FILE"] == auth
    assert os.path.isfile(auth)
    assert os.stat(auth).st_mode & 0o077 == 0
    assert "GRAPE_AUTH_READY" not in env


def test_aishell_prepare_env_without_token_no_ready(tmp_path):
    """无会话凭据不落盘、不误报就绪。"""
    env = {}
    assert AishellDshACPBackend().prepare_env(env, cwd=str(tmp_path)) is None
    assert "GRAPE_AUTH_READY" not in env


class _CapturingAishell(AishellDshACPBackend):
    """真实 backend（真落盘）只替换流式执行：记录交给子进程的那份 env。"""

    def __init__(self):
        self.child_env: dict = {}

    def stream_execute(self, prompt, cwd, session_id="", env=None,
                       max_exec_seconds=600, agent_label=""):
        self.child_env = dict(env or {})
        yield ("done", {"exit_code": 0, "text": "", "oc_session_id": "",
                        "errors": [], "stderr": ""})


class _FailingPrepare(_CapturingAishell):
    def prepare_env(self, env, cwd="", *args, **kwargs):
        raise OSError("write failed")


def _run_stream(cwd, env_extra, backend=None):
    backend = backend or _CapturingAishell()
    list(ex._stream_acp(
        prompt="hi", cwd=str(cwd), session_id="", event_type="issue_opened",
        backend=backend, account="u", user_id=0, env_extra=env_extra,
        bot_token="", user_token="", agent_name="", agent_label="",
        max_exec_seconds=60, repo_key="",
    ))
    return backend


def test_worker_and_direct_ready_signal_consistent(tmp_path):
    """双模式暴露同一就绪信号；worker 子进程 env 里无 token、有凭据文件。"""
    direct = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    _publish_auth_ready(direct, file_channel=False)

    worker = _run_stream(tmp_path, {"GRAPE_SESSION_TOKEN": "tk_worker"}).child_env
    # dsh 在 spawn bash 工具时按 /KEY|PASSWORD|SECRET|TOKEN/i scrub 父 env；这里用
    # 生产侧唯一镜像判据 task_env_file.is_sensitive_name 真做一遍清洗，而不是手工 pop：
    # 判据一旦漂移（把 READY/AUTH_FILE 也算敏感），本用例立刻变红。
    assert tef.is_sensitive_name("GRAPE_SESSION_TOKEN") is True
    assert tef.is_sensitive_name("GRAPE_AUTH_READY") is False
    assert tef.is_sensitive_name("GRAPE_AUTH_FILE") is False
    worker = {k: v for k, v in worker.items() if not tef.is_sensitive_name(k)}
    assert "GRAPE_SESSION_TOKEN" not in worker

    assert direct["GRAPE_AUTH_READY"] == worker["GRAPE_AUTH_READY"] == "1"
    assert worker.get("GRAPE_AUTH_FILE")


def test_stream_does_not_publish_ready_when_auth_file_write_fails(tmp_path):
    """落盘失败 → 子进程不得拿到 READY（即便 env 预置/残留了合规文件）。"""
    stale = _make_auth_file(tmp_path, name=".grape-sess-stale.tok")
    child_env = _run_stream(tmp_path, {
        "GRAPE_SESSION_TOKEN": "tk_worker",
        "GRAPE_AUTH_READY": "1",          # ambient/调用方预置，必须被撤销
        "GRAPE_AUTH_FILE": str(stale),    # 残留合规文件，不得当凭据
    }, backend=_FailingPrepare()).child_env

    assert child_env.get("GRAPE_SESSION_TOKEN") == "tk_worker"   # token 仍在父 env
    assert "GRAPE_AUTH_FILE" not in child_env
    assert "GRAPE_AUTH_READY" not in child_env


class _DummyCliBackend:
    """旧 CLI 入口（_stream_agent_impl）测试桩：走 /bin/true，不真跑引擎。"""

    name = "dummy6562"
    binary = "/bin/true"
    prompt_via_stdin = False
    auth_file_channel = True
    text_separator = "\n"

    def get_env(self, account="", user_id=0):
        return {}

    def prepare_env(self, env, cwd=""):
        path = os.path.join(cwd or ".", ".grape-sess-cli.tok")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("tk_cli")
        os.chmod(path, 0o600)
        env["GRAPE_AUTH_FILE"] = path
        return path

    def build_args(self, prompt, session_id=""):
        return ["/bin/true"]


def _record_publish(monkeypatch):
    calls = []
    orig = ex._publish_auth_ready

    def _rec(env, **kwargs):
        result = orig(env, **kwargs)
        calls.append((dict(env), kwargs, result))
        return result

    monkeypatch.setattr(ex, "_publish_auth_ready", _rec)
    return calls


def test_legacy_cli_entry_publishes_ready(tmp_path, monkeypatch):
    """旧 CLI 入口（_stream_agent_impl）同样走唯一发布点。"""
    backend = _DummyCliBackend()
    monkeypatch.setattr(ex, "get_backend", lambda name: backend)
    calls = _record_publish(monkeypatch)

    list(ex._stream_agent_impl(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend_name=backend.name, account="u", user_id=0,
        env_extra={"GRAPE_SESSION_TOKEN": "tk_cli"},
        bot_token="", user_token="", max_exec_seconds=30, repo_key="",
    ))

    assert calls, "旧 CLI 入口未调用 _publish_auth_ready"
    env, kwargs, result = calls[-1]
    assert kwargs.get("file_channel") is True
    assert (kwargs.get("auth_file") or "").endswith(".grape-sess-cli.tok")
    assert result is True and env.get("GRAPE_AUTH_READY") == "1"


def test_legacy_cli_entry_clears_preset_ready_on_write_failure(tmp_path, monkeypatch):
    """旧 CLI 入口落盘失败时撤销预置 READY（同一发布点口径）。"""
    backend = _DummyCliBackend()

    def _boom(env, cwd="", *args, **kwargs):
        raise OSError("disk full")

    backend.prepare_env = _boom
    monkeypatch.setattr(ex, "get_backend", lambda name: backend)
    calls = _record_publish(monkeypatch)

    list(ex._stream_agent_impl(
        prompt="hi", cwd=str(tmp_path), session_id="", event_type="issue_opened",
        backend_name=backend.name, account="u", user_id=0,
        env_extra={"GRAPE_AUTH_READY": "1"},
        bot_token="", user_token="", max_exec_seconds=30, repo_key="",
    ))

    assert calls, "旧 CLI 入口未调用 _publish_auth_ready"
    env, kwargs, result = calls[-1]
    assert result is False
    assert "GRAPE_AUTH_READY" not in env


def test_auth_ready_survives_acp_whitelist():
    """标记经前缀谓词 + 枚举放行，不被 ACP 子进程白名单裁剪。"""
    assert is_acp_context_env("GRAPE_AUTH_READY")
    assert "GRAPE_AUTH_READY" in ex._ACP_CONTEXT_ENV_KEYS
    envs = _build_acp_envs({}, {"GRAPE_AUTH_READY": "1"})
    assert envs.get("GRAPE_AUTH_READY") == "1"


def test_ready_and_auth_file_survive_dsh_scrub(tmp_path):
    """worker 子进程 env 经 scrub 后 READY/AUTH_FILE 必须仍然可见。"""
    child_env = _run_stream(tmp_path, {"GRAPE_SESSION_TOKEN": "tk_worker"}).child_env
    scrubbed = {k: v for k, v in child_env.items() if not tef.is_sensitive_name(k)}
    assert scrubbed.get("GRAPE_AUTH_READY") == "1"
    assert scrubbed.get("GRAPE_AUTH_FILE") == child_env["GRAPE_AUTH_FILE"]


def test_engines_that_scrub_declare_auth_file_channel():
    """能力位静态守卫：会 scrub 父 env 的引擎必须自报 ``auth_file_channel``。

    ``_publish_auth_ready`` 的推导分支由这个能力位决定：漏声明的 scrub 引擎会被
    当成直连模式，凭据只走 GRAPE_SESSION_TOKEN（已被 scrub）→ 发布假就绪。
    注册表里必须至少有一个 scrub 引擎，否则守卫空转。
    """
    scrubbers = {name: backend for name, backend in ex._BACKENDS.items()
                 if getattr(backend, "scrubs_parent_env", False)}
    assert scrubbers, "守卫空转：注册表里没有任何声明 scrubs_parent_env 的引擎"
    offenders = sorted(
        name for name, backend in scrubbers.items()
        if not getattr(backend, "auth_file_channel", False)
    )
    assert not offenders, (
        f"这些引擎会 scrub token 却未声明 auth_file_channel：{offenders}"
        "（凭据只能经文件通道到达，漏声明会发布假就绪）"
    )


def test_auth_file_usable_accepts_windows_st_mode(tmp_path, monkeypatch):
    """Windows 无 POSIX 0600：权限位校验必须跳过，否则 worker 永远不发布 READY。

    os.stat().st_mode 在 Windows 对普通可写文件返回 0o666，按 0o077 判定会把
    已由 ACL 收紧的凭据文件一律判不可用（#6562 现场）。
    """
    from src.domains.runtime.agents.executor import _auth_file_usable
    p = tmp_path / ".grape-sess-win.tok"
    p.write_text("tk_win", encoding="utf-8")
    os.chmod(p, 0o666)                       # Windows 可写文件在 POSIX 视角下的等价态
    monkeypatch.setattr(ex, "_POSIX_MODE_CHECK", False)   # 走 Windows 分支
    assert _auth_file_usable(str(p), cwd=str(tmp_path)) is True
    monkeypatch.setattr(ex, "_POSIX_MODE_CHECK", True)    # POSIX 仍必须拒绝组/其他可读
    assert _auth_file_usable(str(p), cwd=str(tmp_path)) is False

def test_cloud_sandbox_paths_publish_auth_ready():
    """云沙箱两条装配入口都必须调用同一发布点（#6562）。

    发布点只有本机 ACP / 旧 CLI 时，「与执行模式无关」不成立：云沙箱
    （cloud_sdk）任务会读到空值，消费者迁移后同形故障换个路径复发。
    """
    import inspect
    src = inspect.getsource(ex._run_cloud_sandbox)
    # 结构兜底：两处装配入口都必须经过云沙箱发布助手
    assert "_publish_cloud_auth_ready(_acp_envs" in src, "云沙箱 ACP 路径未发布 GRAPE_AUTH_READY"
    assert "_publish_cloud_auth_ready(_safe_env" in src, "云沙箱 NDJSON 路径未发布 GRAPE_AUTH_READY"


def test_cloud_publish_uses_env_channel_for_direct_backend(tmp_path):
    """直连系后端进云沙箱：按 env 通道发布 READY=1。"""
    import types
    fb = types.SimpleNamespace(name="opencode", auth_file_channel=False, scrubs_parent_env=False)
    env = {"GRAPE_SESSION_TOKEN": "tk_cloud"}
    assert ex._publish_cloud_auth_ready(env, backend=fb, cwd=str(tmp_path), label="[t]") is True
    assert env.get("GRAPE_AUTH_READY") == "1"


def test_cloud_publish_fails_closed_for_scrubbing_backend(tmp_path, caplog):
    """会 scrub 的后端进云沙箱：无 prepare_env → 必须 fail-closed，不能据 token 置位。

    会 scrub 的后端在本路径没有 GRAPE_AUTH_FILE 可认，不得据箱内 token 置 READY=1。
    """
    import logging
    import types
    fb = types.SimpleNamespace(name="aishell-dsh", auth_file_channel=True, scrubs_parent_env=True)
    env = {"GRAPE_SESSION_TOKEN": "tk_worker"}
    with caplog.at_level(logging.WARNING):
        assert ex._publish_cloud_auth_ready(env, backend=fb, cwd=str(tmp_path), label="[t]") is False
    assert "GRAPE_AUTH_READY" not in env
    assert "GRAPE_AUTH_FILE" not in env
    assert any("prepare_env is not on this path" in r.message for r in caplog.records)


def test_publish_records_metric_reason(tmp_path, monkeypatch):
    """指标 reason 维度必须区分 ok / no_token / file_unusable。"""
    from src.domains.insight import observability as obs
    calls = []
    monkeypatch.setattr(obs, "record_runtime_auth_ready",
                        lambda *a: calls.append(a), raising=True)

    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), label="[t]",
                                  backend_name="opencode") is True
    _at = ex._runtime_agent_type("[t]")
    assert calls[-1] == ("opencode", _at, "env", "ok")

    env = {}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), label="[t]",
                                  backend_name="opencode") is False
    assert calls[-1] == ("opencode", _at, "env", "no_token")

    bad = tmp_path / "grape-sess-bad.tok"
    bad.write_text("tk", encoding="utf-8")
    os.chmod(bad, 0o644)                      # 组/其他可读 → 不可信
    env = {}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), file_channel=True,
                                  auth_file=str(bad), label="[t]",
                                  backend_name="aishell-dsh") is False
    assert calls[-1] == ("aishell-dsh", _at, "file", "file_unusable")


def test_scrub_backend_without_declaration_fails_closed(caplog):
    """自报 scrub 却漏声明 ``auth_file_channel``：按文件通道 fail-closed，不发假就绪。

    漏声明的 scrub 后端若被当成直连模式，就会据已洗掉的 token 发布 READY——#6562 原样复发。
    """
    class _Undeclared:
        name = "dsh-like"
        scrubs_parent_env = True

    with caplog.at_level("WARNING", logger="src.domains.runtime.agents.executor"):
        assert ex._backend_auth_file_channel(_Undeclared()) is True
        env = {"GRAPE_SESSION_TOKEN": "tk_scrub"}
        assert ex._publish_cloud_auth_ready(env, backend=_Undeclared(), cwd="",
                                            label="[t]") is False

    assert "GRAPE_AUTH_READY" not in env
    assert any("does not declare auth_file_channel" in r.getMessage()
               for r in caplog.records), "漏声明必须留下告警，便于定位能力位漂移"

"""Issue #7066：npm 全局 bin 幂等并入会话 PATH，装配末尾自检声明的全局 CLI。

复现：`gallery-sdd apply` 经 `npm install -g` 把 openspec 装进 npm 全局 bin，但会话
PATH 不含该目录 → 装成功却 `command -v` not found → 新 worktree 首次
`npm run build:test` 在 check:specs-strict 阶段必红。

守卫四条验收：
  · 幂等：连续两次装配、会话重入后 PATH 中该目录仅一条，原有顺序不变；
  · 降级：npm 缺失/探测失败时会话照常装配，只记 warning、不注入、不抛错；
  · 四入口：本机 ACP / 旧 CLI 直连 / 云沙箱 ACP / 云沙箱 NDJSON 都经唯一发布点
    （``_publish_auth_ready``）交出最终 env，不得逐入口各拼一段；
  · 自检：声明的全局命令不可执行时告警「PATH 缺 npm 全局 bin」，不阻断任务。
"""
import json
import logging
import os

import pytest

from src.domains.runtime.agents import executor as ex
from src.domains.runtime.agents import npm_global_path as npm


@pytest.fixture
def fake_probe(monkeypatch):
    """把 npm 探测固定到给定目录；返回设定函数以覆盖缓存。"""
    state = {"bin_dir": "/opt/npm-global/bin"}

    def _set(bin_dir):
        state["bin_dir"] = bin_dir

    monkeypatch.setattr(npm, "_npm_global_bin_dir", lambda: state["bin_dir"])
    return _set


def test_ensure_injects_when_absent_then_idempotent(fake_probe):
    env = {"PATH": "/usr/bin:/bin"}
    assert npm.ensure_npm_global_bin_on_path(env) == "/opt/npm-global/bin"
    assert env["PATH"] == "/opt/npm-global/bin" + os.pathsep + "/usr/bin:/bin"

    # 连续第二次装配：目录已在 PATH，不叠加、不再前置
    assert npm.ensure_npm_global_bin_on_path(env) == ""
    assert env["PATH"] == "/opt/npm-global/bin" + os.pathsep + "/usr/bin:/bin"


def test_ensure_keeps_existing_entry_and_order(fake_probe):
    """人工/场景预置的同目录不被覆盖，也不被挤到最后。"""
    original = "/usr/bin:/opt/npm-global/bin:/bin"
    env = {"PATH": original}
    assert npm.ensure_npm_global_bin_on_path(env) == ""
    assert env["PATH"] == original


def test_ensure_skips_when_probe_fails(fake_probe):
    fake_probe("")
    env = {"PATH": "/usr/bin:/bin"}
    assert npm.ensure_npm_global_bin_on_path(env) == ""
    assert env["PATH"] == "/usr/bin:/bin"


def test_ensure_does_not_clobber_absent_path(fake_probe):
    """env 无 PATH（远程沙箱只下发任务变量）时不得写成单条目录，子进程默认路径丢失。"""
    env = {"REPO_FULL_NAME": "x/y"}
    assert npm.ensure_npm_global_bin_on_path(env) == ""
    assert "PATH" not in env


def test_probe_failure_degrades_without_raising(monkeypatch):
    """npm 探测抛错只回落空目录，装配不抛异常；失败不固化，下次装配重探测。"""
    monkeypatch.setattr(npm, "_probe_cache", {"resolved": False, "bin_dir": ""})
    calls = {"n": 0}

    def _boom(*a, **k):
        calls["n"] += 1
        raise OSError("npm missing")

    monkeypatch.setattr(npm.subprocess, "run", _boom)
    assert npm._npm_global_bin_dir() == ""
    assert npm._probe_cache["resolved"] is False

    env = {"PATH": "/usr/bin"}
    assert npm.ensure_npm_global_bin_on_path(env) == ""
    assert env["PATH"] == "/usr/bin"
    assert calls["n"] == 2, "探测失败被固化，后续装配不再重试"


def test_probe_runs_outside_lock_and_caches_once(monkeypatch):
    """子进程探测不持有 _probe_lock（并发装配不串行）；成功结果锁内双检写入只探一次。"""
    monkeypatch.setattr(npm, "_probe_cache", {"resolved": False, "bin_dir": ""})
    seen = {"lock_held": None, "calls": 0}

    def _fake_probe():
        seen["lock_held"] = npm._probe_lock.locked()
        seen["calls"] += 1
        return "/opt/npm-global/bin"

    monkeypatch.setattr(npm, "_probe_npm_global_bin_dir", _fake_probe)
    assert npm._npm_global_bin_dir() == "/opt/npm-global/bin"
    assert seen["lock_held"] is False, "探测在锁内执行会串行化并发装配"
    assert seen["calls"] == 1
    assert npm._probe_cache["resolved"] is True
    assert npm._npm_global_bin_dir() == "/opt/npm-global/bin"
    assert seen["calls"] == 1, "成功结果应缓存复用"


def test_self_check_warns_on_missing_declared_cli(tmp_path, monkeypatch, caplog):
    """package.json 段首声明的全局命令不可执行 → 告警且不阻断。"""
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {
            "build:test": "npm run check:specs-strict",
            "check:specs-strict": "openspec validate --strict",
        }
    }), encoding="utf-8")
    monkeypatch.setattr(npm.shutil, "which",
                        lambda name, path=None: None if name == "openspec" else "/usr/bin/" + name)
    monkeypatch.setattr(npm, "_npm_global_bin_dir", lambda: "/opt/npm-global/bin")

    env = {"PATH": "/usr/bin"}
    with caplog.at_level(logging.WARNING):
        missing = npm.check_declared_global_clis(env, cwd=str(tmp_path), label="[t] ")
    assert missing == ["openspec"]
    assert any("PATH 缺 npm 全局 bin" in r.message for r in caplog.records)


def test_self_check_distinguishes_missing_dir_from_missing_command(tmp_path, monkeypatch, caplog):
    """bin 目录已在 PATH、命令只是未安装时，告警不得归因于 PATH 缺目录。"""
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {"check": "openspec validate"}
    }), encoding="utf-8")
    monkeypatch.setattr(npm.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(npm, "_npm_global_bin_dir", lambda: "/opt/npm-global/bin")

    env = {"PATH": "/opt/npm-global/bin:/usr/bin"}
    with caplog.at_level(logging.WARNING):
        assert npm.check_declared_global_clis(env, cwd=str(tmp_path)) == ["openspec"]
    messages = [r.message for r in caplog.records]
    assert any("已在 PATH" in m for m in messages)
    assert not any("PATH 缺 npm 全局 bin" in m for m in messages)


def test_declared_cli_whitelist_is_case_insensitive():
    """GRAPE_REQUIRED_CLIS 里的 npm 大小写变体都按白名单剔除，不误报缺失。"""
    names = npm._declared_global_clis({"GRAPE_REQUIRED_CLIS": "NPM openSpec"}, cwd="")
    assert names == ["openSpec"]


def test_self_check_noop_without_declaration(tmp_path, caplog):
    """无工作区声明（无 package.json）时不做检查、不告警。"""
    with caplog.at_level(logging.WARNING):
        assert npm.check_declared_global_clis({"PATH": "/usr/bin"}, cwd=str(tmp_path)) == []
    assert not any("PATH 缺 npm 全局 bin" in r.message for r in caplog.records)


def test_self_check_passes_when_cli_resolves(tmp_path, monkeypatch, caplog):
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {"check": "openspec validate"}
    }), encoding="utf-8")
    monkeypatch.setattr(npm.shutil, "which", lambda name, path=None: "/opt/npm-global/bin/" + name)
    with caplog.at_level(logging.WARNING):
        assert npm.check_declared_global_clis(
            {"PATH": "/opt/npm-global/bin"}, cwd=str(tmp_path)) == []
    assert not any("PATH 缺 npm 全局 bin" in r.message for r in caplog.records)


def test_publish_point_runs_path_finalize_even_if_it_fails(monkeypatch, tmp_path):
    """PATH 收口异常不得中断凭据发布：最终 env 仍拿到 GRAPE_AUTH_READY。"""
    def _boom(*a, **k):
        raise RuntimeError("probe blew up")

    monkeypatch.setattr(ex, "finalize_agent_path", _boom)
    env = {"GRAPE_SESSION_TOKEN": "tk_direct"}
    assert ex._publish_auth_ready(env, cwd=str(tmp_path), file_channel=False) is True
    assert env["GRAPE_AUTH_READY"] == "1"


def test_publish_point_injects_into_final_env(monkeypatch, tmp_path):
    """发布点把 npm 全局 bin 注入真正交出去的 env（本机 ACP / 旧 CLI 共用）。"""
    monkeypatch.setattr(npm, "_npm_global_bin_dir", lambda: "/opt/npm-global/bin")
    env = {"GRAPE_SESSION_TOKEN": "tk_direct", "PATH": "/usr/bin:/bin"}
    ex._publish_auth_ready(env, cwd=str(tmp_path), file_channel=False)
    assert env["PATH"].startswith("/opt/npm-global/bin" + os.pathsep)


def test_four_entry_points_funnel_through_single_publish_point():
    """四条装配入口都经唯一发布点交出最终 env，PATH 收口只写一处。

    发布点若被拆成逐入口各拼一段，新增入口必然漏一条路径；结构守卫钉住这条约束。
    """
    import inspect

    publish_src = inspect.getsource(ex._publish_auth_ready)
    assert "finalize_agent_path(" in publish_src, "唯一发布点未执行 PATH 收口"

    assert "_publish_auth_ready(env" in inspect.getsource(ex._stream_acp), \
        "本机 ACP 入口未经唯一发布点"
    assert "_publish_auth_ready(env" in inspect.getsource(ex._stream_agent_impl), \
        "旧 CLI 直连入口未经唯一发布点"

    cloud_src = inspect.getsource(ex._run_cloud_sandbox)
    assert "_publish_cloud_auth_ready(_acp_envs" in cloud_src, \
        "云沙箱 ACP 入口未经唯一发布点"
    assert "_publish_cloud_auth_ready(_safe_env" in cloud_src, \
        "云沙箱 NDJSON 入口未经唯一发布点"
    assert "_publish_auth_ready(" in inspect.getsource(ex._publish_cloud_auth_ready), \
        "云沙箱发布助手未委托唯一发布点"
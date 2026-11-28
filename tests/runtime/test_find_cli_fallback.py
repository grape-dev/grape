"""find_cli Linux 发现兜底单测（aishell-dsh 一期改动 #9）。

背景（2026-11-06 远端 Worker E2E 实证）：pip --user 安装的 CLI 落在 ~/.local/bin，
systemd 服务进程 PATH 不含该目录 → worker 发现链扫不到。本测锁死：
- engine_search_paths 在 Linux 返回 ~/.local/bin/<cli> 通用候选
- PATH 查不到时 find_cli 经兜底命中该文件
- 空引擎名不产生候选
"""
import os
import sys

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)

from src.domains.runtime.engine.os_adapter import engine_search_paths, find_cli



def test_linux_search_path_candidate(monkeypatch):
    if sys.platform == "win32":
        return
    home = "/tmp/fakehome-findcli"
    monkeypatch.setenv("HOME", home)
    paths = engine_search_paths("aishell-dsh")
    assert paths == [os.path.join(home, ".local", "bin", "aishell-dsh")]
    assert engine_search_paths("") == []


def test_find_cli_fallback_hits_local_bin(monkeypatch, tmp_path):
    if sys.platform == "win32":
        return
    bindir = tmp_path / ".local" / "bin"
    bindir.mkdir(parents=True)
    cli = bindir / "some-engine-cli"
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    # 名字唯一，PATH 上不可能存在 → which 落空，走 ~/.local/bin 兜底
    assert find_cli("some-engine-cli") == str(cli)


def test_find_cli_untouched_name_still_empty(monkeypatch):
    if sys.platform == "win32":
        return
    monkeypatch.setenv("HOME", "/tmp/definitely-no-such-home-findcli")
    assert find_cli("no-such-engine-xyz") == ""


def test_codearts_runtime_package_candidate(monkeypatch):
    """Issue #471-C2(ACP)：codearts 双版本安装位进兜底候选（顺序在通用候选后）。

    内部版 runtime 包标准解包位 ~/runtime/codearts/installers/bin/ 与华为包
    通用安装位 ~/.codeartsdoer/installers/。PATH 查不到时 find_cli 依序命中。
    """
    if sys.platform == "win32":
        return
    monkeypatch.setenv("HOME", "/tmp/fakehome-codearts")
    paths = engine_search_paths("codearts")
    assert paths[0] == "/tmp/fakehome-codearts/.local/bin/codearts"
    assert "/tmp/fakehome-codearts/runtime/codearts/installers/bin/codearts" in paths
    assert "/tmp/fakehome-codearts/.codeartsdoer/installers/codearts" in paths
    # 其它引擎名不受影响
    assert engine_search_paths("aishell-dsh") == [
        "/tmp/fakehome-codearts/.local/bin/aishell-dsh"]


def test_find_cli_fallback_hits_codearts_runtime_package(monkeypatch, tmp_path):
    """PATH 无 codearts 时，find_cli 兜底命中 runtime 包安装位的二进制。"""
    if sys.platform == "win32":
        return
    cli = tmp_path / "runtime" / "codearts" / "installers" / "bin" / "codearts"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    # PATH 上无 codearts（真实环境多半也没有）→ 兜底命中解包位
    monkeypatch.setattr("src.domains.runtime.engine.os_adapter.which",
                        lambda n: "")
    assert find_cli("codearts") == str(cli)


def test_find_cli_candidates_scan_all_versions(monkeypatch, tmp_path):
    """PR #2272 F1：候选枚举 = PATH 命中在前 + 存在的安装位兜底在后。

    缺失候选剔除、顺序与 find_cli 一致；find_cli 语义 = 首候选。
    """
    if sys.platform == "win32":
        return
    pub = tmp_path / "public" / "codearts"
    pub.parent.mkdir()
    pub.write_text("#!/bin/sh\n", encoding="utf-8"); pub.chmod(0o755)
    inner = tmp_path / "runtime" / "codearts" / "installers" / "bin" / "codearts"
    inner.parent.mkdir(parents=True)
    inner.write_text("#!/bin/sh\n", encoding="utf-8"); inner.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.engine.os_adapter.which",
                        lambda n: str(pub) if n == "codearts" else "")
    from src.domains.runtime.engine.os_adapter import find_cli_candidates
    cands = find_cli_candidates("codearts")
    assert cands[0] == str(pub)
    assert str(inner) in cands
    # ~/.local/bin/codearts 不存在 → 不进候选
    assert os.path.join(str(tmp_path), ".local", "bin", "codearts") not in cands
    # find_cli = 首候选（语义不变）
    assert find_cli("codearts") == cands[0]


def test_find_cli_candidates_dedupe(monkeypatch, tmp_path):
    """同一文件被 which 与安装位同时命中时去重保序。"""
    if sys.platform == "win32":
        return
    inner = tmp_path / "runtime" / "codearts" / "installers" / "bin" / "codearts"
    inner.parent.mkdir(parents=True)
    inner.write_text("#!/bin/sh\n", encoding="utf-8"); inner.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.engine.os_adapter.which",
                        lambda n: str(inner))
    from src.domains.runtime.engine.os_adapter import find_cli_candidates
    assert find_cli_candidates("codearts") == [str(inner)]

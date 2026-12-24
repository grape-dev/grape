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
    assert find_cli("some-engine-cli") == str(cli)


def test_find_cli_untouched_name_still_empty(monkeypatch):
    if sys.platform == "win32":
        return
    monkeypatch.setenv("HOME", "/tmp/definitely-no-such-home-findcli")
    assert find_cli("no-such-engine-xyz") == ""


def test_codearts_runtime_package_candidate(monkeypatch):
    if sys.platform == "win32":
        return
    monkeypatch.setenv("HOME", "/tmp/fakehome-codearts")
    paths = engine_search_paths("codearts")
    assert paths[0] == "/tmp/fakehome-codearts/.local/bin/codearts"
    assert "/tmp/fakehome-codearts/runtime/codearts/installers/bin/codearts" in paths
    assert "/tmp/fakehome-codearts/.codeartsdoer/installers/codearts" in paths
    assert engine_search_paths("aishell-dsh") == [
        "/tmp/fakehome-codearts/.local/bin/aishell-dsh"]


def test_find_cli_fallback_hits_codearts_runtime_package(monkeypatch, tmp_path):
    if sys.platform == "win32":
        return
    cli = tmp_path / "runtime" / "codearts" / "installers" / "bin" / "codearts"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("src.domains.runtime.engine.os_adapter.which",
                        lambda n: "")
    assert find_cli("codearts") == str(cli)


def test_find_cli_candidates_scan_all_versions(monkeypatch, tmp_path):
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
    assert os.path.join(str(tmp_path), ".local", "bin", "codearts") not in cands
    assert find_cli("codearts") == cands[0]


def test_find_cli_candidates_dedupe(monkeypatch, tmp_path):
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

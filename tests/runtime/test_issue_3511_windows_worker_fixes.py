from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def test_atomcode_args_skip_output_format_when_cli_lacks_it(monkeypatch):
    from src.domains.runtime.engine import atomcode as mod

    monkeypatch.setattr(mod, "cli_help_text",
                        lambda binary="atomcode": "Usage: atomcode [OPTIONS]\n  --prompt-file <PATH>")
    args = mod.AtomCodeRuntime().build_args("/tmp/p.txt", "s1")
    assert args[:2] == ["--prompt-file", "/tmp/p.txt"]
    assert "--output-format" not in args, "CLI 不支持时必须不传（否则 exit=2）"
    assert "--dangerously-skip-permissions" not in args
    assert args[-2:] == ["--resume", "s1"]


def test_atomcode_args_keep_output_format_when_supported(monkeypatch):
    from src.domains.runtime.engine import atomcode as mod

    monkeypatch.setattr(mod, "cli_help_text",
                        lambda binary="atomcode": "--output-format <FMT>  --dangerously-skip-permissions")
    args = mod.AtomCodeRuntime().build_args("/tmp/p.txt")
    assert "--output-format" in args and args[args.index("--output-format") + 1] == "jsonl"
    assert "--dangerously-skip-permissions" in args


def test_atomcode_args_unchanged_when_probe_unavailable(monkeypatch):
    from src.domains.runtime.engine import atomcode as mod

    monkeypatch.setattr(mod, "cli_help_text", lambda binary="atomcode": "")
    args = mod.AtomCodeRuntime().build_args("/tmp/p.txt")
    assert "--output-format" in args
    assert "--dangerously-skip-permissions" in args


def test_worker_probe_table_has_atomcode():
    from src.domains.runtime.engine import agent as mod
    from src.domains.runtime.engine.descriptor import get_registry

    assert not hasattr(mod, "_PROBE_COMMANDS"), \
        "agent._PROBE_COMMANDS 已删——命令表单源在 descriptor，勿再回迁"
    probe = get_registry().get("atomcode")["probe"]
    assert probe["command"] == ["atomcode", "-p", "Reply OK"]
    assert probe.get("args_hook") == "atomcode_help_flags"


def test_worker_probe_atomcode_adds_optional_flags_only_when_supported(monkeypatch):
    from src.domains.runtime.engine import probe_dispatch as pmod

    seen: dict = {}

    class _Res:
        returncode = 0
        stdout = "OK"
        stderr = ""

    class _HelpRes:
        returncode = 0
        stdout = ""
        stderr = ""

    def _mk(help_text):
        def _fake_run(cmd, **kwargs):
            if "--help" in cmd:
                h = _HelpRes()
                h.stdout = help_text
                return h
            seen["cmd"] = list(cmd)
            return _Res()
        return _fake_run

    monkeypatch.setattr(pmod.subprocess, "run", _mk("--prompt-file <PATH>"))
    out = pmod.probe_deep("atomcode", "atomcode")
    assert out["status"] == "ok"
    assert "--ephemeral" not in seen["cmd"] and "--no-tools" not in seen["cmd"]

    monkeypatch.setattr(pmod.subprocess, "run", _mk("--ephemeral --no-tools"))
    out = pmod.probe_deep("atomcode", "atomcode")
    assert out["status"] == "ok"
    assert "--ephemeral" in seen["cmd"] and "--no-tools" in seen["cmd"]


@pytest.mark.parametrize("arch,expected", [
    ("AMD64", 41), ("amd64", 41), ("x86_64", 41), ("X64", 41),
    ("arm64", 198), ("aarch64", 198), ("ARM64", 198),
])
def test_seccomp_socket_syscall_nr(arch, expected):
    from src.domains.runtime.agents.sandbox.isolation.seccomp import socket_syscall_nr

    assert socket_syscall_nr(arch) == expected


def test_seccomp_open_disabled_outside_posix(monkeypatch):
    from src.domains.runtime.agents.sandbox.isolation import seccomp as mod

    prog = mod.BPFSocketFilter()
    monkeypatch.setattr(type(prog), "_SECCOMP_SUPPORTED", False, raising=False)
    assert prog.open() == -1


def test_overlay_attempted_on_windows_with_junction_tier(monkeypatch):
    from src.domains.runtime.agents import hermes_acp as mod

    monkeypatch.setattr(mod.os, "name", "nt")
    assert mod._overlay_supported() is True
    assert callable(mod._junction_dir) and callable(mod._overlay_looks_usable)


def test_overlay_supported_true_on_posix(monkeypatch):
    from src.domains.runtime.agents import hermes_acp as mod

    monkeypatch.setattr(mod.os, "name", "posix")
    assert mod._overlay_supported() is True


def _worker_deps() -> list[str]:
    sys.path.insert(0, str(REPO))
    from src.kernel.worker_package import WORKER_DEPS

    def base(dep: str) -> str:
        return re.split(r"[><=!~;\[ ]", dep, maxsplit=1)[0].strip().lower().replace("-", "_")

    return [base(d) for d in WORKER_DEPS]


def test_install_worker_sh_deps_cover_worker_deps():
    text = (REPO / "scripts" / "install-worker.sh").read_text(encoding="utf-8")
    m = re.search(r'^WORKER_DEPS="([^"]+)"', text, re.M)
    assert m, "install-worker.sh 的 WORKER_DEPS 声明丢了"
    declared = {d.lower().replace("-", "_") for d in m.group(1).split()}
    missing = [d for d in _worker_deps() if d not in declared]
    assert not missing, f"install-worker.sh 缺依赖: {missing}"


def test_install_worker_ps1_deps_cover_worker_deps():
    text = (REPO / "scripts" / "install-worker.ps1").read_text(encoding="utf-8")
    m = re.search(r"^\$workerDeps\s*=\s*@\(([^)]*)\)", text, re.M)
    assert m, "install-worker.ps1 的 $workerDeps 声明丢了"
    declared = {d.strip().strip('"').lower().replace("-", "_")
                for d in m.group(1).split(",") if d.strip()}
    missing = [d for d in _worker_deps() if d not in declared]
    assert not missing, f"install-worker.ps1 缺依赖: {missing}"


def test_token_service_degrades_when_port_unbound(monkeypatch):
    from src.kernel.ports import tokens as _tokens_port
    from src.kernel import token_service

    monkeypatch.setattr(_tokens_port, "is_bound", lambda: False)
    monkeypatch.setattr(
        _tokens_port, "get_credential",
        lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("kernel port 'tokens' is not bound. The assembly layer")),
        raising=False)
    from src.kernel.ports._base import PortNotBound
    import src.kernel.ports.vcs_provider as _vcs_port
    monkeypatch.setattr(
        _vcs_port, "create_provider_from_repo_key",
        lambda _rk: (_ for _ in ()).throw(PortNotBound("tokens")))

    res = token_service.resolve_repo_config_level("gitcode/grape-dev/grape")
    assert res.level == ""
    assert res.repo_key == "gitcode/grape-dev/grape"


def test_dependency_check_skips_level_probe_when_port_unbound(monkeypatch, caplog):
    import logging
    from src.kernel.ports import tokens as _tokens_port
    from src.domains.runtime.engine import dependency_check as mod

    monkeypatch.setattr(_tokens_port, "is_bound", lambda: False)
    task = {"id": "t1", "repo_key": "gitcode/a/b", "agent_type": "coding",
            "prompt": "do it", "skill": "coding"}
    with caplog.at_level(logging.DEBUG):
        mod.validate_task_dependencies(task=task, engine_name="opencode")
    msgs = [r.message for r in caplog.records]
    assert not [m for m in msgs if "no repo token config" in m], \
        "worker 上不该刷 repo token 级别告警"

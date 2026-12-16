"""Issue #6736 — 本机引擎发现闸门与 GUI/CLI 候选区分。

- 关闭本机引擎识别时，发现入口在候选扫描/能力探测前返回空集，不产生子进程；
- 独立 Worker 的发现路径不受该开关影响；
- 码道桌面宿主（``codearts.exe`` 位于桌面安装根）不是 CLI 候选，能力探测不执行它，
  而 pip 全局脚本生成的同名 ``.exe`` 仍按 CLI 处理。
"""
import pytest

ENV = "GRAPE_DISABLE_LOCAL_ENGINE"


@pytest.fixture(autouse=True)
def _isolate_switch(monkeypatch, tmp_path):
    monkeypatch.delenv(ENV, raising=False)
    from src.domains.runtime.engine import engine_select as es
    monkeypatch.setattr(es, "_ENGINE_SELECTION_PATH",
                        str(tmp_path / "engine-selection-absent.json"))


def _codearts_gui_path(tmp_path, monkeypatch):
    from src.domains.runtime.engine import os_adapter as osa
    monkeypatch.setattr(osa, "_IS_WINDOWS", True)
    local = tmp_path / "Local"
    program_files = tmp_path / "PF"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("PROGRAMFILES", str(program_files))
    return local / "Programs" / "codearts" / "codearts.exe"


def test_discover_backends_short_circuits_before_candidate_scan(monkeypatch):
    monkeypatch.setenv(ENV, "1")
    from src.domains.runtime.engine import os_adapter as osa
    from src.domains.runtime.agents import executor as ex

    scans: list[str] = []
    monkeypatch.setattr(osa, "find_cli_candidates",
                        lambda name: scans.append(name) or [])

    assert ex.discover_backends() == []
    assert scans == []


def test_worker_discovery_bypasses_local_switch(monkeypatch):
    monkeypatch.setenv(ENV, "1")
    from src.domains.runtime.engine import os_adapter as osa
    from src.domains.runtime.agents import executor as ex

    monkeypatch.setattr(osa, "find_cli_candidates", lambda name: [])
    with ex.local_discovery_bypass():
        rows = ex.discover_backends()

    assert rows, "worker discovery must still enumerate descriptors"
    assert all(row["installed"] is False for row in rows)


def test_find_cli_candidates_skips_codearts_desktop_host(monkeypatch, tmp_path):
    from src.domains.runtime.engine import os_adapter as osa

    gui = _codearts_gui_path(tmp_path, monkeypatch)
    cli = tmp_path / "PF" / "codearts" / "codearts.cmd"
    cli.parent.mkdir(parents=True)
    cli.write_text("", encoding="utf-8")

    monkeypatch.setattr(osa, "which",
                        lambda name: str(gui) if name == "codearts" else "")
    monkeypatch.setattr(osa, "engine_search_paths",
                        lambda name: [str(gui), str(cli)]
                        if name == "codearts" else [])

    assert osa.find_cli_candidates("codearts") == [str(cli)]


def test_pip_script_exe_stays_cli(monkeypatch, tmp_path):
    from src.domains.runtime.engine import os_adapter as osa

    _codearts_gui_path(tmp_path, monkeypatch)
    pip_exe = tmp_path / "Local" / "Programs" / "Python" / "Scripts" / "codearts.exe"

    assert osa.is_gui_desktop_host("codearts", str(pip_exe)) is False


def test_codearts_acp_capable_skips_gui_without_spawning(monkeypatch, tmp_path):
    from src.domains.runtime.agents import codearts_acp as ca
    from src.domains.runtime.agents import cli_capability_probe as probe

    gui = _codearts_gui_path(tmp_path, monkeypatch)

    def _must_not_probe(*_args, **_kwargs):
        raise AssertionError("GUI desktop host must not run a capability probe")

    monkeypatch.setattr(probe, "run_capability_probe", _must_not_probe)

    assert ca.codearts_acp_capable(str(gui)) is False


def test_local_runtimes_short_circuits_before_discovery(monkeypatch):
    monkeypatch.setenv(ENV, "1")
    from src.domains.mgmt.user import local_runtimes as lr
    from src.domains.runtime import public as rt_public

    scans: list[int] = []
    monkeypatch.setattr(rt_public, "discover_runtimes",
                        lambda *args, **kwargs: scans.append(1) or [])

    assert lr.probe_and_persist_local_runtimes() == {"probed": [], "installed": []}
    assert scans == []


def test_engine_probe_now_short_circuits(monkeypatch):
    monkeypatch.setenv(ENV, "1")
    from src.domains.insight.observability import engine_probe
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "discover_backends",
                        lambda *args, **kwargs: pytest.fail("must not discover"))

    assert engine_probe.probe_now()["status"] == "skip"

def test_suite_is_registered_in_ci_workflow():
    """本套件必须登记进 CI 白名单：lint.yml 是逐文件清单、无目录兜底。"""
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    assert "tests/runtime/test_issue_6736_local_engine_discovery_gate.py" in wf, (
        "本套件未登记进 .github/workflows/lint.yml（CI 逐文件白名单，无目录级兜底）")

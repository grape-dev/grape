from __future__ import annotations

import re

import pytest

ENV = "RUNTIME_EXCLUDE_ENGINES"


def _set_env(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)



@pytest.mark.parametrize("raw", [None, "", "   ", " , "])
def test_unset_or_empty_excludes_nothing(monkeypatch, raw):
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    _set_env(monkeypatch, raw)
    assert is_engine_excluded("cursor") is False
    assert is_engine_excluded("opencode") is False


def test_case_insensitive_and_alias_normalization(monkeypatch):
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    _set_env(monkeypatch, " CuRsOr , AISHELL ")
    assert is_engine_excluded("cursor") is True
    assert is_engine_excluded("CURSOR") is True
    assert is_engine_excluded("aishell") is True
    assert is_engine_excluded("hwcloud") is True
    assert is_engine_excluded("aishell-dsh") is False
    assert is_engine_excluded("opencode") is False
    assert is_engine_excluded("codearts-acp") is False


def test_composite_runtime_name_matches_first_segment(monkeypatch):
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    _set_env(monkeypatch, "cursor,codearts")
    assert is_engine_excluded("cursor:tpl:prov:1") is True
    assert is_engine_excluded("codearts:any") is True
    assert is_engine_excluded("opencode:tpl:prov:1") is False
    assert is_engine_excluded("codearts-acp") is False
    assert is_engine_excluded("codearts-acp:tpl:prov:1") is False


def test_unknown_token_still_exact_matches(monkeypatch):
    from src.domains.runtime.engine.engine_exclude import is_engine_excluded
    _set_env(monkeypatch, "my-custom-engine")
    assert is_engine_excluded("my-custom-engine") is True
    assert is_engine_excluded("cursor") is False



def test_discover_backends_skips_excluded_before_candidate_scan(monkeypatch):
    from src.domains.runtime.agents import executor
    from src.domains.runtime.engine import os_adapter

    _set_env(monkeypatch, "cursor")
    seen = []

    class _FakeRegistry:
        def discover_map(self):
            return {
                "cursor": {"cli": "cursor", "pip": "cursor"},
                "codex": {"cli": "codex", "pip": "codex"},
            }

    monkeypatch.setattr("src.domains.runtime.engine.descriptor.get_registry",
                        lambda: _FakeRegistry())

    def _fake_candidates(cli):
        seen.append(cli)
        return []

    monkeypatch.setattr(os_adapter, "find_cli_candidates", _fake_candidates)

    with executor.local_discovery_bypass():
        rows = executor.discover_backends()

    assert [r["name"] for r in rows] == ["codex"]
    assert seen == ["codex"], f"排除引擎不得进入候选扫描，实际调用 {seen}"



def test_worker_discover_skips_excluded_before_version_probe(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    from src.domains.runtime.engine import backend_capability

    _set_env(monkeypatch, "cursor")
    monkeypatch.setattr(
        "src.domains.runtime.engine.registry.discover_runtimes",
        lambda: [
            {"name": "cursor", "installed": True, "cli_path": "/fake/bin/cursor"},
            {"name": "opencode", "installed": False, "cli_path": ""},
        ])

    cap_calls = []
    monkeypatch.setattr(backend_capability, "probe_engine_capability",
                        lambda name, cli="": cap_calls.append(name) or {"status": "unknown"})

    def _boom(*a, **k):
        raise AssertionError("excluded engine must not spawn --version/capability probe")

    monkeypatch.setattr("subprocess.run", _boom)
    monkeypatch.setattr("src.domains.runtime.engine.engine_model.detect_engine_model",
                        lambda name: "")

    out = ag._discover_local_runtimes()
    assert [r["name"] for r in out] == ["opencode"]
    assert cap_calls == ["opencode"]


def test_cheap_scan_skips_excluded(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")
    monkeypatch.setattr(
        "src.domains.runtime.engine.registry.discover_runtimes",
        lambda: [
            {"name": "cursor", "installed": True, "cli_path": "/x/cursor"},
            {"name": "codex", "installed": True, "cli_path": "/x/codex"},
        ])
    rows = ag._scan_installed_cheap()
    assert [r["name"] for r in rows] == ["codex"]



def test_probe_local_engines_filters_excluded_without_spawn(monkeypatch):
    from src.domains.runtime.engine import local_probe
    _set_env(monkeypatch, "cursor")

    def _boom(*a, **k):
        raise AssertionError("excluded engine must not spawn probe")

    monkeypatch.setattr(local_probe.subprocess, "run", _boom)
    out = local_probe.probe_local_engines([
        {"name": "cursor", "cli_path": "/fake/bin/cursor", "installed": True},
        {"name": "codex", "cli_path": "", "installed": False},
    ])
    assert [r["name"] for r in out] == ["codex"]


def test_probe_local_engines_without_exclusion_still_probes(monkeypatch):
    from src.domains.runtime.engine import local_probe
    _set_env(monkeypatch, None)
    monkeypatch.setattr(local_probe.subprocess, "run", lambda *a, **k: None)
    out = local_probe.probe_local_engines([
        {"name": "cursor", "cli_path": "/fake/bin/cursor", "installed": False},
    ])
    assert [r["name"] for r in out] == ["cursor"]


def test_probe_deep_skips_excluded_before_spawn(monkeypatch):
    from src.domains.runtime.engine import probe_dispatch
    _set_env(monkeypatch, "cursor")

    def _boom(*a, **k):
        raise AssertionError("excluded engine must not spawn deep probe")

    monkeypatch.setattr(probe_dispatch.subprocess, "run", _boom)
    out = probe_dispatch.probe_deep("cursor", "/fake/bin/cursor")
    assert out["status"] == "skip"
    assert ENV in out["error"]


def test_probe_engine_worker_returns_skip_for_excluded(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")
    monkeypatch.setattr("src.domains.runtime.engine.probe_dispatch.subprocess.run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawn")))
    out = ag._probe_engine_worker("cursor", "/fake/bin/cursor")
    assert out["status"] == "skip"



def test_first_probe_window_skips_excluded(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")
    probed = []
    ag._probe_engines_first_window(
        [{"name": "cursor", "installed": True, "cli_path": "/x/cursor"}],
        window=0.1,
        probe_fn=lambda eng: probed.append(eng["name"]) or {"status": "ok"},
        sleep_fn=lambda s: None,
    )
    assert probed == []


def test_worker_probe_once_skips_excluded_even_if_discovery_leaks(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")
    monkeypatch.setattr(ag, "_discover_local_runtimes",
                        lambda: [{"name": "cursor", "installed": True, "cli_path": "/x/cursor"}])
    probed = []
    monkeypatch.setattr(ag, "_probe_engine_worker",
                        lambda *a, **k: probed.append(a[0]) or {"status": "ok", "latency": 0})

    ag._worker_probe_once()
    assert probed == []


def test_worker_probe_loop_skips_excluded(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")

    class _StopLoop(Exception):
        pass

    sleeps = [_StopLoop(), _StopLoop()]

    def _sleep(s):
        raise sleeps.pop(0)

    monkeypatch.setattr(ag._time_mod, "sleep", _sleep)
    monkeypatch.setattr(ag, "_discover_local_runtimes",
                        lambda: [{"name": "cursor", "installed": True, "cli_path": "/x/cursor"}])
    monkeypatch.setattr(ag, "_probe_engine_worker",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawn probe")))

    with pytest.raises(_StopLoop):
        ag._worker_probe_loop()


def test_probe_after_registration_skips_excluded_engine(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")
    monkeypatch.setattr(ag, "_worker_probe_once", lambda deadline=None: None)
    windows = []
    monkeypatch.setattr(ag, "_start_first_probe_window",
                        lambda engines, reason="startup": windows.append(
                            [e["name"] for e in engines]) or None)

    out = ag._probe_after_registration([{"name": "cursor", "installed": True}])
    assert out == []
    assert windows == []


def test_probe_after_registration_keeps_other_engines(monkeypatch):
    import src.domains.runtime.engine.agent as ag
    _set_env(monkeypatch, "cursor")
    monkeypatch.setattr(ag, "_worker_probe_once", lambda deadline=None: None)
    windows = []
    monkeypatch.setattr(ag, "_start_first_probe_window",
                        lambda engines, reason="startup": windows.append(
                            [e["name"] for e in engines]) or None)

    out = ag._probe_after_registration([{"name": "codex", "installed": True}])
    assert [e["name"] for e in out] == ["codex"]
    assert windows == [["codex"]]


def test_new_engines_ignores_excluded_for_reregister_and_fast_scan(monkeypatch):
    import src.domains.runtime.engine.agent as ag

    _set_env(monkeypatch, "cursor")
    windows = []
    monkeypatch.setattr(ag, "_start_first_probe_window",
                        lambda engines, reason="install": windows.append(
                            [e["name"] for e in engines]) or None)
    assert ag._probe_after_reregister(
        [], [{"name": "cursor", "installed": True}, {"name": "codex", "installed": True}]) \
        == [{"name": "codex", "installed": True}]
    assert windows == [["codex"]]

    added = ag._fast_install_triggered([], scan_fn=lambda: [
        {"name": "cursor", "installed": True, "cli_path": "/x/cursor"}])
    assert added == []

    _set_env(monkeypatch, None)
    added = ag._fast_install_triggered([], scan_fn=lambda: [
        {"name": "cursor", "installed": True, "cli_path": "/x/cursor"}])
    assert [e["name"] for e in added] == ["cursor"]



def test_install_worker_sh_template_and_preservation():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "scripts" / "install-worker.sh").read_text(
        encoding="utf-8")
    assert "# RUNTIME_EXCLUDE_ENGINES=cursor,codearts" in text
    m = re.search(r"_MANAGED_KEYS_RE='([^']+)'", text)
    assert m, "install-worker.sh 缺少 _MANAGED_KEYS_RE"
    managed_re = m.group(1)
    assert not re.search(managed_re, "RUNTIME_EXCLUDE_ENGINES=cursor,codearts")
    assert re.search(managed_re, "RUNTIME_TOKEN=abc")


def test_install_worker_ps1_template_and_preservation():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "scripts" / "install-worker.ps1").read_text(
        encoding="utf-8")
    assert "# RUNTIME_EXCLUDE_ENGINES=cursor,codearts" in text
    m = re.search(r"\$managedKeyPattern = '([^']+)'", text)
    assert m, "install-worker.ps1 缺少 $managedKeyPattern"
    managed_re = m.group(1)
    assert not re.search(managed_re, "RUNTIME_EXCLUDE_ENGINES=cursor,codearts")
    assert not re.search(managed_re, "HERMES_CUSTOM_API_DEEPSEEK_COM_API_KEY=xxx")
    assert re.search(managed_re, "RUNTIME_TOKEN=abc")


def test_start_worker_ps1_env_regex_accepts_exclude_key():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "scripts" / "start-worker.ps1").read_text(
        encoding="utf-8")
    m = re.search(r"if \(\$_ -match '([^']+)'\)", text)
    assert m, "start-worker.ps1 缺少 runtime.env 解析正则"
    hit = re.match(m.group(1), "RUNTIME_EXCLUDE_ENGINES=cursor,codearts")
    assert hit and hit.group(1) == "RUNTIME_EXCLUDE_ENGINES"

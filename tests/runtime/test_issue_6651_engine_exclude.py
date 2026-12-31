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
    # Shared CLI closure: codearts and codearts-acp both discover cli=codearts.
    assert is_engine_excluded("codearts-acp") is True
    assert is_engine_excluded("codearts-acp:tpl:prov:1") is True


def test_shared_cli_sibling_descriptor_excluded(monkeypatch):
    from src.domains.runtime.engine.engine_exclude import excluded_engines, is_engine_excluded
    _set_env(monkeypatch, "codearts-acp")
    assert is_engine_excluded("codearts") is True
    assert "codearts" in excluded_engines()
    assert is_engine_excluded("cursor") is False


def test_exclusion_logs_and_increments_counter(monkeypatch, caplog):
    from src.domains.runtime.engine import engine_exclude as ee
    _set_env(monkeypatch, "cursor")
    caplog.clear()
    with caplog.at_level("DEBUG"):
        assert ee.is_engine_excluded("cursor", entry="discover") is True
        assert ee.is_engine_excluded("cursor", entry="discover") is True
    assert any("RUNTIME_EXCLUDE_ENGINES active" in r.message for r in caplog.records)
    assert any("entry=discover" in r.message for r in caplog.records)
    if ee._exclude_total is not None:
        c = ee._exclude_total.labels(entry="discover", engine="cursor")
        assert c._value.get() >= 2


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
    m2 = re.search(r"\^\(([^)]+)\)=", managed_re)
    assert m2, "managedKeyPattern 缺少分组"
    keys = set(m2.group(1).split("|"))
    env_block = re.search(r'\$envContent = @"(.*?)"@', text, re.S)
    assert env_block, "install-worker.ps1 缺少 runtime.env 模板"
    template_lines = [ln for ln in env_block.group(1).splitlines()
                      if not ln.strip().startswith("#")]
    written = {m.group(1) for m in re.finditer(r"([A-Z][A-Z0-9_]*)=", "\n".join(template_lines))}
    assert {"RUNTIME_TOKEN", "GRAPE_WORKER_CONFIG_DIR"} <= written
    assert keys == written, f"managed/written drift: managed-only={sorted(keys - written)} written-only={sorted(written - keys)}"
    assert {"CLOUD_WORKER_TOKEN", "GRAPESANDBOX_DISABLED_PLATFORMS",
            "GRAPE_ALLOW_ROOT_ENGINE"}.isdisjoint(keys)
    refused = re.search(r"\$refusedKeyPattern = '([^']+)'", text)
    assert refused, "install-worker.ps1 缺少 $refusedKeyPattern"
    refused_re = refused.group(1)
    assert re.search(refused_re, "JWT_SECRET=abc")
    assert re.search(refused_re, "export JWT_SECRET=abc")
    assert not re.search(refused_re, "RUNTIME_TOKEN=abc")
    sh_text = (Path(__file__).resolve().parents[2] / "scripts" / "install-worker.sh").read_text(
        encoding="utf-8")
    sh_m = re.search(r"_MANAGED_KEYS_RE='\^\(([^)]+)\)='", sh_text)
    assert sh_m, "install-worker.sh 缺少 _MANAGED_KEYS_RE 分组"
    sh_keys = set(sh_m.group(1).split("|"))
    assert keys <= sh_keys, f"ps1 managed keys missing from sh: {sorted(keys - sh_keys)}"
    assert "JWT_SECRET=" in sh_text


def test_start_worker_ps1_env_regex_accepts_exclude_key():
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2] / "scripts" / "start-worker.ps1").read_text(
        encoding="utf-8")
    m = re.search(r"if \(\$_ -match '([^']+)'\)", text)
    assert m, "start-worker.ps1 缺少 runtime.env 解析正则"
    hit = re.match(m.group(1), "RUNTIME_EXCLUDE_ENGINES=cursor,codearts")
    assert hit and hit.group(1) == "RUNTIME_EXCLUDE_ENGINES"


@pytest.fixture()
def local_db(monkeypatch):
    import sqlite3
    import threading

    c = sqlite3.connect(":memory:", check_same_thread=False)
    c.executescript("""
    CREATE TABLE agent_runtimes (
        id INTEGER PRIMARY KEY, name TEXT DEFAULT '', display_name TEXT DEFAULT '',
        credential_id INTEGER DEFAULT 0, scope TEXT DEFAULT 'global',
        owner_id TEXT DEFAULT '', owner_name TEXT DEFAULT '', status TEXT DEFAULT 'offline',
        healthy INTEGER DEFAULT 1, installed INTEGER DEFAULT 1, last_seen_at TEXT,
        updated_at TEXT DEFAULT '', cli_path TEXT DEFAULT '', version TEXT DEFAULT '',
        pip_package TEXT DEFAULT '', local_skills TEXT DEFAULT '[]',
        skill_scan_result TEXT DEFAULT '', host_name TEXT DEFAULT '',
        probe_status TEXT DEFAULT 'ok', probe_latency INTEGER DEFAULT 0,
        probe_error TEXT DEFAULT '', probe_last TEXT DEFAULT '',
        probe_ok_streak INTEGER DEFAULT 0, probe_fail_count INTEGER DEFAULT 0,
        probe_last_ok_at TEXT DEFAULT '', engine_uid VARCHAR(36) DEFAULT NULL,
        scene_tags TEXT DEFAULT '["default"]', runtime_info TEXT DEFAULT '',
        role_tags TEXT DEFAULT '', agent_tags TEXT DEFAULT '[]', org_id INTEGER DEFAULT 0
    );
    CREATE TABLE runtime_credentials (
        id INTEGER PRIMARY KEY, scope TEXT DEFAULT 'global', owner_id TEXT DEFAULT '',
        owner_name TEXT DEFAULT '', device_name TEXT DEFAULT '', status TEXT DEFAULT 'active'
    );
    CREATE TABLE engine_capabilities (
        runtime_id INTEGER, tag TEXT, max_concurrent INTEGER DEFAULT 4,
        priority INTEGER DEFAULT 50, enabled INTEGER DEFAULT 1,
        created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '',
        engine_uid VARCHAR(36) DEFAULT NULL
    );
    """)
    import src.kernel.session_manager as sm
    monkeypatch.setattr(sm, "db", c)
    monkeypatch.setattr(sm, "db_lock", threading.RLock())
    monkeypatch.setenv("GRAPE_PIPELINE_MODE", "legacy")
    monkeypatch.delenv("GRAPE_DISABLE_LOCAL_ENGINE", raising=False)
    yield c
    c.close()


def test_upsert_keeps_excluded_engine_row_offline(local_db, monkeypatch):
    """Issue #6651 QA F1：排除引擎不进快照时保留行并标 offline，不 prune/不改绑。"""
    from src.domains.runtime import public as rt
    import datetime as _dt

    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c = local_db
    c.execute(
        "INSERT INTO agent_runtimes (name, display_name, credential_id, scope, owner_id, "
        "status, healthy, installed, host_name, last_seen_at, updated_at) "
        "VALUES ('cursor','Cursor',0,'global','','online',1,1,'host-a',?,?)",
        (now, now))
    rid = c.execute("SELECT id FROM agent_runtimes WHERE name='cursor'").fetchone()[0]
    c.commit()
    _set_env(monkeypatch, "cursor")

    out = rt.upsert_local_runtimes([], "global", "", "host-a", now)

    row = c.execute(
        "SELECT id, status, healthy, installed, probe_status, probe_error "
        "FROM agent_runtimes WHERE name='cursor'").fetchone()
    assert row is not None, "excluded row must not be physically pruned"
    assert row[0] == rid
    assert (row[1], row[2], row[3]) == ("offline", 0, 0)
    assert out.get("pruned", 0) == 0

    # All-excluded snapshot still keeps other excluded rows when a non-excluded
    # engine is present in the same probe round.
    c.execute(
        "INSERT INTO agent_runtimes (name, display_name, credential_id, scope, owner_id, "
        "status, healthy, installed, host_name, last_seen_at, updated_at) "
        "VALUES ('codex','Codex',0,'global','','online',1,1,'host-a',?,?)",
        (now, now))
    c.commit()
    _set_env(monkeypatch, "cursor,codex")
    rt.upsert_local_runtimes(
        [{"name": "opencode", "installed": True, "healthy": True, "probe_status": "ok",
          "display_name": "OpenCode", "cli_path": "/x/opencode"}],
        "global", "", "host-a", now)
    names = {r[0] for r in c.execute(
        "SELECT name FROM agent_runtimes WHERE host_name='host-a'").fetchall()}
    assert {"cursor", "codex", "opencode"} <= names


def test_upsert_empty_snapshot_keeps_non_excluded_rows(local_db, monkeypatch):
    from src.domains.runtime import public as rt
    import datetime as _dt

    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    c = local_db
    c.execute(
        "INSERT INTO agent_runtimes (name, display_name, credential_id, scope, owner_id, "
        "status, healthy, installed, host_name, last_seen_at, updated_at) "
        "VALUES ('cursor','Cursor',0,'global','','online',1,1,'host-a',?,?)",
        (now, now))
    c.execute(
        "INSERT INTO agent_runtimes (name, display_name, credential_id, scope, owner_id, "
        "status, healthy, installed, host_name, last_seen_at, updated_at) "
        "VALUES ('opencode','OpenCode',0,'global','','online',1,1,'host-a',?,?)",
        (now, now))
    c.commit()
    _set_env(monkeypatch, "cursor")

    out = rt.upsert_local_runtimes([], "global", "", "host-a", now)

    remaining = {r[0] for r in c.execute(
        "SELECT name FROM agent_runtimes WHERE host_name='host-a'").fetchall()}
    assert remaining == {"cursor", "opencode"}
    assert out.get("pruned", 0) == 0

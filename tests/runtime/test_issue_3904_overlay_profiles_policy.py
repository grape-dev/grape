import inspect
import logging
import os
import sqlite3
import sys

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
sys.path.insert(0, ROOT)
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_sessions.db"))

from src.domains.runtime.engine.agent import _backend_for_engine
from src.domains.runtime.agents import hermes_acp
from src.domains.runtime.engine import usage_collect


def _mk_src_home(tmp_path, entries):
    src = tmp_path / "src_home"
    src.mkdir()
    (src / "config.yaml").write_text("tool_progress: old\n", encoding="utf-8")
    (src / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    for name, children in entries.items():
        p = src / name
        p.mkdir(parents=True, exist_ok=True)
        for i in range(children):
            child = p / f"item{i}"
            if name == "tools":
                child.mkdir()
            else:
                child.write_text("x", encoding="utf-8")
    return str(src)


def test_required_and_not_mirrored_are_disjoint():
    overlap = set(hermes_acp._OVERLAY_REQUIRED_ENTRIES) & set(hermes_acp._OVERLAY_NOT_MIRRORED)
    assert not overlap, (
        f"必需清单与构建跳过清单出现交集 {sorted(overlap)} —— "
        "这正是 #3904 的互斥缺陷：构建不产出、自检却必需 → 100% 回退共享 home")


@pytest.mark.skipif(sys.platform.startswith("win"), reason="symlink 语义在 Windows 需特权")
def test_profiles_present_in_src_builds_usable_overlay(tmp_path):
    src = _mk_src_home(tmp_path, {"tools": 1, "installs": 1, "skills": 1,
                                 "plugins": 1, "profiles": 2})
    (tmp_path / "src_home" / "auth.json").write_text("{}", encoding="utf-8")
    iso = str(tmp_path / "iso")
    os.makedirs(iso)

    hermes_acp._build_overlay_home(iso, src)

    profiles = os.path.join(iso, "profiles")
    assert os.path.exists(profiles), "profiles 必须进 overlay（跳过即互斥）"
    assert os.path.islink(profiles), "profiles 按只读共享资产 symlink"
    assert hermes_acp._overlay_unusable_reasons(iso, src) == []
    assert hermes_acp._overlay_looks_usable(iso, src) is True


def test_legacy_empty_profiles_dir_replaced_by_symlink(tmp_path):
    if sys.platform.startswith("win"):
        pytest.skip("symlink 语义在 Windows 需特权")
    src = _mk_src_home(tmp_path, {"profiles": 1})
    iso = str(tmp_path / "iso")
    os.makedirs(os.path.join(iso, "profiles"))
    hermes_acp._build_overlay_home(iso, src)
    assert os.path.islink(os.path.join(iso, "profiles"))
    assert hermes_acp._overlay_looks_usable(iso, src) is True


@pytest.mark.skipif(sys.platform.startswith("win"), reason="symlink 语义在 Windows 需特权")
def test_profiles_only_src_home_is_usable(tmp_path):
    src = _mk_src_home(tmp_path, {"profiles": 1})
    iso = str(tmp_path / "iso")
    os.makedirs(iso)
    hermes_acp._build_overlay_home(iso, src)
    assert hermes_acp._overlay_looks_usable(iso, src) is True


def test_missing_required_entry_reports_reason(tmp_path):
    src = _mk_src_home(tmp_path, {"tools": 1, "profiles": 1})
    iso = str(tmp_path / "iso")
    os.makedirs(iso)
    os.makedirs(os.path.join(iso, "profiles"))
    reasons = hermes_acp._overlay_unusable_reasons(iso, src)
    assert any(r.startswith("tools:") for r in reasons), reasons
    assert hermes_acp._overlay_looks_usable(iso, src) is False
    for entry in hermes_acp._OVERLAY_NOT_MIRRORED:
        assert not any(r.startswith(f"{entry}:") for r in reasons), (entry, reasons)


def test_runtime_and_install_missing_still_unusable(tmp_path):
    src = _mk_src_home(tmp_path, {"tools": 1, "installs": 1, "skills": 1})
    iso = str(tmp_path / "iso")
    os.makedirs(iso)
    os.makedirs(os.path.join(iso, "skills"))
    assert hermes_acp._overlay_looks_usable(iso, src) is False
    reasons = hermes_acp._overlay_unusable_reasons(iso, src)
    assert {r.split(":", 1)[0] for r in reasons} == {"tools", "installs", "skills"}


def test_fallback_counter_increments():
    before = hermes_acp.overlay_fallback_total()
    assert hermes_acp._record_overlay_fallback() == before + 1
    assert hermes_acp.overlay_fallback_total() == before + 1


def test_stream_execute_logs_structured_fallback():
    src = inspect.getsource(hermes_acp.HermesACPBackend.stream_execute)
    assert "ACP_OVERLAY_FALLBACK" in src
    assert "total=" in src and "tier=" in src and "reasons=" in src
    assert "_overlay_unusable_reasons(" in src
    assert "_record_overlay_fallback(" in src


def _mk_state_db(path, rows):
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_write_tokens INTEGER, reasoning_tokens INTEGER);")
    conn.executemany(
        "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_usage_collect_falls_back_to_shared_home_state_db(tmp_path, monkeypatch):
    shared = tmp_path / "shared-hermes"
    shared.mkdir()
    _mk_state_db(str(shared / "state.db"),
                 [("s1", "claude-x", "", 100, 20, 5, 0, 3)])
    monkeypatch.setenv("HERMES_HOME", str(shared))
    cwd = str(tmp_path / "workspace")
    os.makedirs(cwd)

    assert usage_collect._hermes_state_db_paths(cwd) == [
        os.path.join(usage_collect._hermes_iso_home(cwd), "state.db")]

    hermes_acp._mark_shared_home_fallback(cwd)
    paths = usage_collect._hermes_state_db_paths(cwd)
    assert len(paths) == 2 and paths[1] == str(shared / "state.db"), paths

    col = usage_collect.UsageCollector("hermes", cwd=cwd, session_id="s1")
    col._baseline = {"hermes": {}}
    recs = col.finish()
    assert len(recs) == 1 and recs[0]["input"] == 100, recs


def test_unmarked_cwd_does_not_read_shared_ledger(tmp_path, monkeypatch):
    shared = tmp_path / "shared-hermes"
    shared.mkdir()
    _mk_state_db(str(shared / "state.db"),
                 [("s1", "m", "", 999, 0, 0, 0, 0)])
    monkeypatch.setenv("HERMES_HOME", str(shared))
    cwd = str(tmp_path / "untouched-workspace")
    os.makedirs(cwd)
    col = usage_collect.UsageCollector("hermes", cwd=cwd, session_id="s1")
    col._baseline = {"hermes": {}}
    assert col.finish() == []


def test_baseline_snapshot_before_fallback_excludes_history(tmp_path, monkeypatch):
    shared = tmp_path / "shared-hermes"
    shared.mkdir()
    _mk_state_db(str(shared / "state.db"), [
        ("s1", "claude-x", "", 100, 20, 5, 0, 3),
        ("s2", "claude-y", "", 777, 0, 0, 0, 0),
    ])
    monkeypatch.setenv("HERMES_HOME", str(shared))
    cwd = str(tmp_path / "workspace")
    os.makedirs(cwd)

    col = usage_collect.UsageCollector("hermes", cwd=cwd, session_id="s1")
    col.start()
    hermes_acp._mark_shared_home_fallback(cwd)
    assert col.finish() == [], "共享库历史累计不得计入本次任务"


def test_baseline_before_fallback_counts_only_delta(tmp_path, monkeypatch):
    shared = tmp_path / "shared-hermes"
    shared.mkdir()
    db = str(shared / "state.db")
    _mk_state_db(db, [
        ("s1", "claude-x", "", 100, 0, 0, 0, 0),
        ("s2", "claude-y", "", 777, 0, 0, 0, 0),
    ])
    monkeypatch.setenv("HERMES_HOME", str(shared))
    cwd = str(tmp_path / "workspace")
    os.makedirs(cwd)

    col = usage_collect.UsageCollector("hermes", cwd=cwd, session_id="s1")
    col.start()
    hermes_acp._mark_shared_home_fallback(cwd)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE session_model_usage SET input_tokens=160 WHERE session_id='s1'")
    conn.commit()
    conn.close()

    recs = col.finish()
    assert len(recs) == 1, recs
    assert recs[0]["model"] == "claude-x"
    assert recs[0]["input"] == 60, recs


def test_overlay_and_shared_baselines_are_separated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    shared = tmp_path / "shared-hermes"
    shared.mkdir()
    _mk_state_db(str(shared / "state.db"), [("s1", "m", "", 100, 0, 0, 0, 0)])
    monkeypatch.setenv("HERMES_HOME", str(shared))
    cwd = str(tmp_path / "workspace")
    os.makedirs(cwd)
    iso = usage_collect._hermes_iso_home(cwd)
    os.makedirs(iso)
    overlay_db = os.path.join(iso, "state.db")
    _mk_state_db(overlay_db, [("s1", "m", "", 40, 0, 0, 0, 0)])

    col = usage_collect.UsageCollector("hermes", cwd=cwd, session_id="s1")
    col.start()
    conn = sqlite3.connect(overlay_db)
    conn.execute("UPDATE session_model_usage SET input_tokens=70 WHERE session_id='s1'")
    conn.commit()
    conn.close()

    recs = col.finish()
    assert len(recs) == 1 and recs[0]["input"] == 30, recs


def test_usage_collect_missing_ledger_is_silent(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty-home"))
    cwd = str(tmp_path / "workspace")
    os.makedirs(cwd)
    col = usage_collect.UsageCollector("hermes", cwd=cwd, session_id="s1")
    with caplog.at_level(logging.WARNING, logger=usage_collect.log.name):
        col._baseline = {"hermes": {}}
        assert col.finish() == []
    noise = [r for r in caplog.records
             if r.levelno >= logging.WARNING and "sqlite" in r.getMessage()]
    assert not noise, [r.getMessage() for r in noise]

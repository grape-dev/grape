import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import src.domains.runtime.engine.registry

from scripts.engine_descriptor_drift import collect_drift


def test_current_tree_has_no_drift():
    drifts = collect_drift()
    assert drifts == [], f"检测到 descriptor 漂移: {drifts}"


def test_known_list_drift_detected(monkeypatch):
    from src.domains.runtime.agents import executor
    original = list(executor.discover_backends.__code__.co_consts)
    real = executor.discover_backends

    def fake_discover():
        results = real()
        for r in results:
            if r["name"] == "hermes":
                r["cli_path"] = r["cli_path"]
        results.append({"name": "drift-engine", "installed": False, "cli_path": None,
                        "pip_package": ""})
        return results

    monkeypatch.setattr(executor, "discover_backends", fake_discover)
    drifts = collect_drift()
    assert any("discover/known" in d for d in drifts), f"known 表漂移未检出: {drifts}"


def test_probe_impl_drift_detected(monkeypatch):
    from src.domains.runtime.engine import probe_dispatch
    monkeypatch.delitem(probe_dispatch._ACP_IMPLS, "hermes_acp")
    drifts = collect_drift()
    assert any("probe.impl 未注册" in d and "hermes" in d for d in drifts), \
        f"probe.impl 漂移未检出: {drifts}"


def test_registry_drift_detected(monkeypatch):
    from src.domains.runtime.agents.sandbox.backends import engine_strategies
    monkeypatch.setitem(engine_strategies.ENGINE_REGISTRY, "drift-engine", object())
    drifts = collect_drift()
    assert any("ENGINE_REGISTRY" in d for d in drifts), f"ENGINE_REGISTRY 漂移未检出: {drifts}"


def test_prefix_map_drift_detected(monkeypatch):
    import scripts.engine_descriptor_drift as drift_mod
    frozen = dict(drift_mod._FROZEN_PREFIX)
    frozen["drift-prefix"] = "hermes"
    monkeypatch.setattr(drift_mod, "_FROZEN_PREFIX", frozen)
    drifts = collect_drift()
    assert any("prefix map 漂移" in d for d in drifts), f"prefix map 漂移未检出: {drifts}"


def test_known_cli_drift_detected(monkeypatch):
    from src.domains.runtime.agents import executor
    real = executor.discover_backends

    def fake_discover():
        results = real()
        for r in results:
            if r["name"] == "hermes":
                r["cli"] = "wrong-cli"
        return results

    monkeypatch.setattr(executor, "discover_backends", fake_discover)
    drifts = collect_drift()
    assert any("discover/known cli" in d for d in drifts), f"known cli 漂移未检出: {drifts}"


def test_device_known_drift_detected(monkeypatch):
    from src.domains.mgmt.user import db as user_db
    from scripts.engine_descriptor_drift import _db_known_source_check
    src = open(user_db.__file__, encoding="utf-8").read()
    drifted = src.replace('"opencode", "codearts", "hermes", "codex", "cursor", "atomcode"',
                          '"opencode", "codearts"')
    problems = _db_known_source_check(drifted, {"opencode", "codearts", "hermes", "codex",
                                               "cursor", "atomcode"})
    assert problems, "db._KNOWN 漂移未检出"

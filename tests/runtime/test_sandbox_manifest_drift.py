from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import scripts.sandbox_manifest_drift as drift


def test_current_tree_has_no_drift():
    problems = drift.collect_drift()
    assert problems == [], "检测到 sandbox manifest 漂移:\n" + "\n".join(problems)


def test_priority_baseline_drift_detected(monkeypatch):
    frozen = dict(drift._FROZEN_PRIORITY)
    frozen["cubesandbox"] = 1
    monkeypatch.setattr(drift, "_FROZEN_PRIORITY", frozen)
    problems = drift.collect_drift()
    assert any("priority 漂移" in p and "cubesandbox" in p for p in problems), problems


def test_manifest_field_drift_detected(monkeypatch):
    adapters = drift.cloud_adapters()
    assert adapters
    adapter = next(
        (a for a, _p, _m in adapters if getattr(a, "platform", None) == "cubesandbox"),
        None,
    )
    assert adapter is not None, "cubesandbox adapter missing; platform renamed/removed?"
    drifted = dict(adapter.MANIFEST)
    drifted["display_name"] = "drifted-name"
    monkeypatch.setattr(adapter, "MANIFEST", drifted, raising=False)
    problems = drift.collect_drift()
    assert any("display_name 漂移" in p for p in problems), problems


def test_declared_capability_without_implementation_detected(monkeypatch):
    adapters = drift.cloud_adapters()
    adapter = next(
        (a for a, _p, _m in adapters if getattr(a, "platform", None) == "cubesandbox"),
        None,
    )
    assert adapter is not None, "cubesandbox adapter missing; platform renamed/removed?"
    monkeypatch.delattr(type(adapter), "list_templates", raising=False)
    problems = drift.collect_drift()
    assert any("list_templates" in p and "实现面缺失" in p for p in problems), problems


def test_scatter_whitelist_drift_detected(monkeypatch):
    monkeypatch.setattr(drift, "_SCATTER_WHITELIST", {})
    problems = drift.collect_drift()
    assert any("散布判定回潮" in p for p in problems), problems


def test_expand_templates_priority_source_drift_detected(monkeypatch, tmp_path):
    broken = tmp_path / "cloud_worker.py"
    broken.write_text(
        "def _expand_templates(templates):\n"
        "    priority = {'cubesandbox': 50, 'devbox': 100}\n"
        "    return priority\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(drift, "_EXPAND_PRIORITY_SOURCE", str(broken))
    problems = drift.collect_drift()
    assert any("_expand_templates" in p for p in problems), problems

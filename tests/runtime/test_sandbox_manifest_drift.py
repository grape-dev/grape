"""Issue #5124 桶1：沙箱 MANIFEST drift 脚本单测——人为造漂移必红。

对账面（见 scripts/sandbox_manifest_drift.py）：
1. adapter 类属性 ←→ MANIFEST
2. adapter priority ←→ 冻结基线
3. capabilities ←→ 实现面双向等价
4. 消费方散布判定 ←→ 冻结白名单
5. _expand_templates 的 priority 派生链
"""
from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import scripts.sandbox_manifest_drift as drift  # noqa: E402


def test_current_tree_has_no_drift():
    """当前树必须零漂移（CI 门禁的 GREEN 基线）。"""
    problems = drift.collect_drift()
    assert problems == [], "检测到 sandbox manifest 漂移:\n" + "\n".join(problems)


def test_priority_baseline_drift_detected(monkeypatch):
    """冻结基线人为推进/篡改必须红（基线变更须显式说明）。"""
    frozen = dict(drift._FROZEN_PRIORITY)
    frozen["cubesandbox"] = 1
    monkeypatch.setattr(drift, "_FROZEN_PRIORITY", frozen)
    problems = drift.collect_drift()
    assert any("priority 漂移" in p and "cubesandbox" in p for p in problems), problems


def test_manifest_field_drift_detected(monkeypatch):
    """MANIFEST 与 adapter 类属性不一致必须红。"""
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
    """声明了实现面不存在的 capability 必须红。"""
    adapters = drift.cloud_adapters()
    adapter = next(
        (a for a, _p, _m in adapters if getattr(a, "platform", None) == "cubesandbox"),
        None,
    )
    assert adapter is not None, "cubesandbox adapter missing; platform renamed/removed?"
    # 人为制造「声明但实现缺失」：移除 list_templates 实现（MANIFEST 仍声明）
    monkeypatch.delattr(type(adapter), "list_templates", raising=False)
    problems = drift.collect_drift()
    assert any("list_templates" in p and "实现面缺失" in p for p in problems), problems


def test_scatter_whitelist_drift_detected(monkeypatch):
    """散布判定新增必须红（白名单收紧到 0 后存量应被检出）。"""
    monkeypatch.setattr(drift, "_SCATTER_WHITELIST", {})
    problems = drift.collect_drift()
    assert any("散布判定回潮" in p for p in problems), problems


def test_expand_templates_priority_source_drift_detected(monkeypatch, tmp_path):
    """_expand_templates 回退平台名硬编码优先级必须红。"""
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

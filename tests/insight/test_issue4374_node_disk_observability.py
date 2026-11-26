"""Issue #4374：节点磁盘水位指标 + 90/95 两级告警（指标/规则/通道对齐）。

覆盖：
1. ``evaluate_rows``：可用字节派生 used%、陈旧/缺数据判 stale、无数据不当满盘；
2. ``collect_node_disk``：gauge 带 host/runtime_id/stale；陈旧后数值归零；
3. ``max_used_percent``：只取非陈旧节点最大值，无数据返回 None（未知不告警）；
4. SEED_RULES 与 deploy/alerts.yml 两级阈值/seed_source 对齐，0 字节节点可触发 critical。
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))


def _row(avail=10 * 1024 ** 3, total=40 * 1024 ** 3, reported="now",
         inode_avail=100000, inode_total=1000000, host="worker-a", rid=9,
         pressure=""):
    if reported == "now":
        reported = datetime.now(timezone.utc).isoformat()
    elif reported == "old":
        reported = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    return (1, rid, host, avail, total, inode_avail, inode_total, reported, pressure)


@pytest.fixture()
def node_disk(monkeypatch):
    pytest.importorskip("prometheus_client")
    from prometheus_client import CollectorRegistry
    from src.domains.insight.observability import node_disk

    monkeypatch.setattr(node_disk, "_gauges", None)
    node_disk.reset_known_keys()
    reg = CollectorRegistry()
    node_disk.install(reg)
    yield node_disk, reg
    node_disk.reset_known_keys()


def _latest(reg):
    from prometheus_client import generate_latest
    return generate_latest(reg).decode()


def test_evaluate_rows_derives_used_and_stale(node_disk):
    nd, _reg = node_disk
    out = nd.evaluate_rows([_row(avail=4 * 1024 ** 3, total=40 * 1024 ** 3)])
    assert out[0]["stale"] == 0
    assert out[0]["used_percent"] == 90.0
    assert nd.evaluate_rows([_row(reported="old")])[0]["stale"] == 1
    missing = nd.evaluate_rows([_row(avail=None, total=None)])[0]
    assert missing["stale"] == 1 and missing["used_percent"] == 0.0


def test_stale_series_zeroed_not_retained(node_disk):
    nd, reg = node_disk
    nd.collect_node_disk(rows=[_row(avail=2 * 1024 ** 3)], now=time.time())
    body = _latest(reg)
    assert 'grape_runtime_disk_avail_bytes{host="worker-a",runtime_id="9",stale="0"}' in body
    # 下一次上报过期：stale=0 序列必须归零，stale=1 承载 0 值（不保留旧值伪装健康）
    nd.collect_node_disk(rows=[_row(avail=2 * 1024 ** 3, reported="old")], now=time.time())
    body = _latest(reg)
    assert 'grape_runtime_disk_avail_bytes{host="worker-a",runtime_id="9",stale="0"} 0.0' in body
    assert 'grape_runtime_disk_used_percent{host="worker-a",runtime_id="9",stale="0"} 0.0' in body


def test_disappeared_runtime_zeroed(node_disk):
    nd, reg = node_disk
    nd.collect_node_disk(rows=[_row()], now=time.time())
    nd.collect_node_disk(rows=[], now=time.time())
    body = _latest(reg)
    assert 'grape_runtime_disk_avail_bytes{host="worker-a",runtime_id="9",stale="1"} 0.0' in body


def test_disappeared_key_retired_from_known_set(node_disk):
    """QA #2259 Optional：``_known_keys`` 只增不减 → 消失即归零一次并移出集合。

    凭据吊销/删除后若仍留在集合里，每轮都会重写 4 gauge × 2 stale 变体，序列数随
    时间单调增长；重新上报时由 ``update(current)`` 重新纳入，不丢序列。
    """
    nd, reg = node_disk
    nd.collect_node_disk(rows=[_row()], now=time.time())
    assert ("worker-a", 9) in nd._known_keys

    nd.collect_node_disk(rows=[], now=time.time())
    body = _latest(reg)
    assert 'grape_runtime_disk_avail_bytes{host="worker-a",runtime_id="9",stale="1"} 0.0' in body
    assert ("worker-a", 9) not in nd._known_keys, "消失的 key 归零后必须移出集合"

    # 节点恢复上报：重新纳入并写回真实值（不受上一轮退休影响）
    nd.collect_node_disk(rows=[_row(avail=2 * 1024 ** 3)], now=time.time())
    assert ("worker-a", 9) in nd._known_keys
    assert 'stale="0"' in _latest(reg)


def test_max_used_percent_ignores_stale_and_none(node_disk):
    nd, _reg = node_disk
    assert nd.max_used_percent(rows=[], now=time.time()) is None
    rows = [_row(avail=4 * 1024 ** 3, host="a", rid=1),
            _row(avail=1, reported="old", host="b", rid=2)]
    assert nd.max_used_percent(rows=rows, now=time.time()) == 90.0


def test_dirty_capacity_types_do_not_break_batch(node_disk):
    """脏类型（字符串/null 混排）单行降级 stale=1，不得打断整批采样。

    QA #2259 Nit：``float(total or 0)`` 原先在 try 之外，脏类型会抛 ValueError
    让调用方整批丢弃（其余健康节点也失去水位）。
    """
    nd, _reg = node_disk
    now_iso = datetime.now(timezone.utc).isoformat()
    out = nd.evaluate_rows([
        (1, 1, "dirty-1", {}, "nonsense", None, None, now_iso, ""),
        (1, 2, "dirty-2", "12abc", 100, None, None, now_iso, ""),
        _row(avail=4 * 1024 ** 3, total=40 * 1024 ** 3, host="ok", rid=3),
    ], now=time.time())
    assert len(out) == 3
    assert out[0]["stale"] == 1 and out[0]["total"] == 0
    assert out[1]["stale"] == 1 and out[1]["used_percent"] == 0.0
    assert out[2]["stale"] == 0 and out[2]["used_percent"] == 90.0


def test_seed_rules_and_yml_two_levels_aligned():
    from src.domains.insight.observability import alerts as al

    import yaml
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    with open(os.path.join(root, "deploy", "alerts.yml"), encoding="utf-8") as f:
        rules = {r["alert"]: r for g in yaml.safe_load(f)["groups"] for r in g["rules"]}

    seed = {r["name"]: r for r in al.SEED_RULES
            if r["name"].startswith("runtime_disk_pressure")}
    assert seed["runtime_disk_pressure_warning"]["threshold"] == 90
    assert seed["runtime_disk_pressure_warning"]["severity"] == "warning"
    assert seed["runtime_disk_pressure_critical"]["threshold"] == 95
    assert seed["runtime_disk_pressure_critical"]["severity"] == "critical"
    for name in ("runtime_disk_pressure_warning", "runtime_disk_pressure_critical"):
        assert seed[name]["level"] == "platform"
        assert seed[name]["metric"] == "runtime_disk_max_used_percent"
        src = seed[name]["seed_source"]
        assert src in rules, f"seed_source {src} 必须在 deploy/alerts.yml 真实存在"

    assert ">= 90" in rules["GrapeRuntimeDiskPressureWarning"]["expr"]
    assert ">= 95" in rules["GrapeRuntimeDiskPressureCritical"]["expr"]
    assert rules["GrapeRuntimeDiskPressureCritical"]["labels"]["severity"] == "critical"
    assert 'stale="0"' in rules["GrapeRuntimeDiskPressureCritical"]["expr"]
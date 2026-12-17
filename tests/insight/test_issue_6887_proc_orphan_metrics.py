"""Issue #6887：进程 orphan 巡检计数——心跳落库 → 控制面 scrape 按 host 采样。

worker 最小依赖不含 prometheus_client、agent 进程也没有 /metrics 端点，节点巡检计数只能
靠心跳进 runtime_credentials，再由控制面 /metrics 按 host 暴露为
``grape_node_proc_orphan_*``（同 #4445 grape_node_tmp_* / #5370 codearts 残留）。
这组用例守住该通路与「失联 host 摘序列」两态。
"""
import pytest

from src.domains.insight.observability import proc_orphan


def test_collect_node_metrics_uses_best_row_per_host(monkeypatch):
    from src.domains.runtime import public as rt_public

    rows = [
        # 同一 host 两行：控制面进程的 0 值行 + worker 上报的真实值行 → 取 removed 大者
        ("nodeA", "api", 0, 0, 0, 0, None),
        ("nodeA", "worker", 7, 12, 1, 0, None),
        ("nodeB", "worker", 3, 4, 0, 0, None),
    ]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    proc_orphan._collect_node_metrics()

    assert proc_orphan._node_gauges["proc_orphan_removed_total"] \
        .labels(host="nodeA")._value.get() == 7
    assert proc_orphan._node_gauges["proc_orphan_kept_total"] \
        .labels(host="nodeA")._value.get() == 12
    assert proc_orphan._node_gauges["proc_orphan_escalated_total"] \
        .labels(host="nodeA")._value.get() == 1
    assert proc_orphan._node_gauges["proc_orphan_removed_total"] \
        .labels(host="nodeB")._value.get() == 3


def test_collect_node_metrics_tolerates_bad_rows(monkeypatch):
    """缺列/脏值不得抛异常（否则整个 /metrics 采样链被带崩）。"""
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [(None, None, "not-a-number", None, None, None, None), ()])
    proc_orphan._collect_node_metrics()
    assert proc_orphan._node_gauges["proc_orphan_removed_total"] \
        .labels(host="unknown")._value.get() == 0


def test_collect_node_metrics_swallows_query_failure(monkeypatch):
    from src.domains.runtime import public as rt_public

    def _boom(_name):
        raise RuntimeError("db down")

    monkeypatch.setattr(rt_public, "read_all_any", _boom)
    proc_orphan._collect_node_metrics()  # 不抛


def test_local_snapshot_feeds_local_gauges(monkeypatch):
    """本机 scrape：控制面自身巡检计数直接来自 cleanup 快照。"""
    from src.domains.runtime.engine import cleanup

    monkeypatch.setattr(cleanup, "proc_orphan_metrics_snapshot",
                        lambda: {"proc_orphan_removed_total": 5,
                                 "proc_orphan_kept_total": 6,
                                 "proc_orphan_escalated_total": 2,
                                 "proc_orphan_failed_total": 1})
    monkeypatch.setattr(proc_orphan, "_collect_node_metrics", lambda: None)

    proc_orphan.collect_proc_orphan_metrics()

    assert proc_orphan._local_gauges["proc_orphan_removed_total"]._value.get() == 5
    assert proc_orphan._local_gauges["proc_orphan_failed_total"]._value.get() == 1


def test_node_series_are_exposed_in_metrics_payload():
    """上线验收口径：/metrics 文本里必须出现节点巡检系列名（Prometheus 可抓取）。"""
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs

    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert "grape_node_proc_orphan_removed_total" in body
    assert "grape_proc_orphan_kept_total" in body

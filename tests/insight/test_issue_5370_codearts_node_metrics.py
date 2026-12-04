"""Issue #5370（PR #2879 第 4 轮复审 F1）：codearts 残留指标——心跳落库 → 控制面 scrape 采样。

远端 worker 最小依赖不含 prometheus_client、agent 进程也没有 /metrics 端点，
节点 codearts per-task 残留只能靠心跳进 runtime_credentials，再由控制面 /metrics
按 host 暴露为 grape_node_codearts_tasks_residual_*（同 #4445 grape_node_tmp_*）。
这组用例守住该通路。
"""
import pytest

from src.domains.insight.observability import codearts_tasks


def test_collect_node_metrics_uses_best_row_per_host(monkeypatch):
    from src.domains.runtime import public as rt_public

    rows = [
        # 同一 host 两行：控制面进程的 0 值行 + worker 上报的真实值行 → 取 bytes 大者
        ("nodeA", "api", 0, 0.0, None),
        ("nodeA", "worker", 7, 21 * 1024 * 1024 * 1024, None),
        ("nodeB", "worker", 3, 1024.0, None),
    ]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    codearts_tasks._collect_node_metrics()

    assert codearts_tasks._node_dirs_gauge.labels(host="nodeA")._value.get() == 7
    assert codearts_tasks._node_bytes_gauge.labels(host="nodeA")._value.get() \
        == pytest.approx(21 * 1024 * 1024 * 1024)
    assert codearts_tasks._node_dirs_gauge.labels(host="nodeB")._value.get() == 3


def test_collect_node_metrics_tolerates_bad_rows(monkeypatch):
    """缺列/脏值不得抛异常（否则整个 /metrics 采样链被带崩）。"""
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [(None, None, "not-a-number", None, None), ()])
    codearts_tasks._collect_node_metrics()
    assert codearts_tasks._node_dirs_gauge.labels(host="unknown")._value.get() == 0
    assert codearts_tasks._node_bytes_gauge.labels(host="unknown")._value.get() == 0.0


def test_collect_node_metrics_swallows_query_failure(monkeypatch):
    from src.domains.runtime import public as rt_public

    def _boom(_name):
        raise RuntimeError("db down")

    monkeypatch.setattr(rt_public, "read_all_any", _boom)
    codearts_tasks._collect_node_metrics()  # 不抛


def test_node_series_are_exposed_in_metrics_payload():
    """上线验收口径：/metrics 文本里必须出现节点 codearts 系列名（Prometheus 可抓取）。"""
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs

    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert "grape_node_codearts_tasks_residual_dirs" in body
    assert "grape_node_codearts_tasks_residual_bytes" in body
    assert "grape_codearts_tasks_residual_dirs" in body
    assert "grape_codearts_tasks_residual_bytes" in body


def test_stale_host_is_not_exported(monkeypatch):
    """worker 失联节点不再暴露序列，避免告警永久挂住（口径同 #4445 QA 教训）。

    第 5 轮 QA CS8-03：不用 ``labels(host=...)`` 取值判——对不存在的 host 调
    ``labels()`` 反而会新建序列，断言恒绿；改为对 /metrics 文本断言。
    """
    pytest.importorskip("prometheus_client")
    from datetime import datetime, timedelta, timezone
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs
    from src.domains.runtime import public as rt_public

    fresh = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    rows = [
        ("nodeLive5", "worker", 51, 10 * 1024 * 1024 * 1024, fresh),
        ("nodeGone5", "worker", 99, 30 * 1024 * 1024 * 1024, stale),
    ]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    codearts_tasks._collect_node_metrics()

    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert 'host="nodeLive5"' in body
    assert 'host="nodeGone5"' not in body


def test_disappeared_host_series_removed(monkeypatch):
    """上一轮导出过、本轮消失的 host 必须 remove()，残留读数不得继续暴露。"""
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeX", "worker", 5, 4096.0, None)])
    codearts_tasks._collect_node_metrics()
    assert codearts_tasks._node_dirs_gauge.labels(host="nodeX")._value.get() == 5

    # 下一轮 nodeX 消失
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: [])
    codearts_tasks._collect_node_metrics()
    # labeled child 被 remove：重新 labels() 会是干净默认值，而非残留 5
    assert codearts_tasks._node_dirs_gauge.labels(host="nodeX")._value.get() == 0

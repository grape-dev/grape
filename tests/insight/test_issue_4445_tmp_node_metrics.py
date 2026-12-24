"""Issue #4445：worker 节点 /tmp 指标（心跳落库 → 控制面 scrape 采样）回归。

远端 worker 最小依赖不含 prometheus_client、agent 进程也没有 /metrics 端点，
节点 /tmp 水位与 janitor 累计量只能靠心跳进 runtime_credentials，再由控制面 /metrics
按 host 暴露为 grape_node_tmp_*。这组用例守住该通路（同 Issue #3773 的 acp_state_db_*）。
"""
import pytest

from src.domains.insight.observability import tmp_usage


def test_collect_node_tmp_metrics_uses_best_row_per_host(monkeypatch):
    from src.domains.runtime import public as rt_public

    rows = [
        # 同一 host 的两行：控制面进程的 0 值行 + worker 上报的真实值行 → 取后者
        ("nodeA", "api", 0.0, 0, 0.0),
        ("nodeA", "worker", 93.5, 42, 1048576.0),
        ("nodeB", "worker", 55.0, 7, 2048.0),
    ]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    tmp_usage._collect_node_tmp_metrics()

    assert tmp_usage._node_ratio_gauge.labels(host="nodeA")._value.get() == pytest.approx(0.935)
    assert tmp_usage._node_janitor_items_gauge.labels(host="nodeA")._value.get() == 42
    assert tmp_usage._node_janitor_bytes_gauge.labels(host="nodeA")._value.get() == 1048576.0
    assert tmp_usage._node_ratio_gauge.labels(host="nodeB")._value.get() == pytest.approx(0.55)


def test_collect_node_session_tmpdir_metrics(monkeypatch):
    """Issue #7146：会话临时根空间预检累计量随心跳按 host 出节点序列。"""
    from src.domains.runtime import public as rt_public

    rows = [("nodeS", "worker", 50.0, 0, 0.0, None, 3, 2, 1)]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    tmp_usage._collect_node_tmp_metrics()

    assert tmp_usage._node_session_space_fallback_gauge.labels(host="nodeS") \
        ._value.get() == 3
    assert tmp_usage._node_session_high_usage_gauge.labels(host="nodeS") \
        ._value.get() == 2
    assert tmp_usage._node_session_unavailable_gauge.labels(host="nodeS") \
        ._value.get() == 1


def test_collect_node_tmp_metrics_tolerates_bad_rows(monkeypatch):
    """缺列/脏值不得抛异常（否则整个 /metrics 采样链被带崩）。"""
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [(None, None, "not-a-number", None, None), ()])
    tmp_usage._collect_node_tmp_metrics()
    assert tmp_usage._node_ratio_gauge.labels(host="unknown")._value.get() == 0.0


def test_collect_node_tmp_metrics_swallows_query_failure(monkeypatch):
    from src.domains.runtime import public as rt_public

    def _boom(_name):
        raise RuntimeError("db down")

    monkeypatch.setattr(rt_public, "read_all_any", _boom)
    tmp_usage._collect_node_tmp_metrics()  # 不抛


def test_node_series_are_exposed_in_metrics_payload():
    """上线验收口径：/metrics 文本里必须出现节点 /tmp 系列名（可供 Prometheus 抓取）。"""
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs

    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert "grape_node_tmp_used_ratio" in body
    assert "grape_node_tmp_janitor_removed_items_total" in body
    assert "grape_node_tmp_janitor_removed_bytes_total" in body
    assert "grape_node_session_tmpdir_space_fallback_total" in body
    assert "grape_node_session_tmpdir_high_usage_total" in body
    assert "grape_node_session_tmpdir_unavailable_total" in body
    assert "grape_tmpfs_used_ratio" in body

def test_stale_host_is_not_exported(monkeypatch):
    """第二轮 Optional：heartbeat 过期的节点不再暴露序列，避免告警永久挂住。"""
    from datetime import datetime, timedelta, timezone

    from src.domains.runtime import public as rt_public

    fresh = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    rows = [
        ("nodeLive", "worker", 96.0, 11, 1024.0, fresh),
        ("nodeGone", "worker", 99.0, 5, 512.0, stale),
    ]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    tmp_usage._collect_node_tmp_metrics()

    assert tmp_usage._node_ratio_gauge.labels(host="nodeLive")._value.get() \
        == pytest.approx(0.96)
    # 失联节点从未被设置过 → 值为 0（无该 host 的序列读数）
    assert tmp_usage._node_ratio_gauge.labels(host="nodeGone")._value.get() == 0.0


def test_fresh_row_wins_over_stale_row_for_same_host(monkeypatch):
    """同 host 一行过期 + 一行新鲜（控制面 0 值行）→ 不得因为过期行把 host 整条丢掉。"""
    from datetime import datetime, timedelta, timezone

    from src.domains.runtime import public as rt_public

    fresh = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    rows = [
        ("nodeMix", "worker", 95.0, 9, 900.0, stale),
        ("nodeMix", "api", 41.0, 2, 20.0, fresh),
    ]
    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: rows)

    tmp_usage._collect_node_tmp_metrics()

    assert tmp_usage._node_ratio_gauge.labels(host="nodeMix")._value.get() \
        == pytest.approx(0.41)


def test_unparseable_last_seen_is_not_treated_as_stale(monkeypatch):
    """脏 last_seen_at 不得让节点凭空消失（解析失败保持原行为）。"""
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeDirty", "worker", 88.0, 1, 1.0, "??")])
    tmp_usage._collect_node_tmp_metrics()
    assert tmp_usage._node_ratio_gauge.labels(host="nodeDirty")._value.get() \
        == pytest.approx(0.88)


def test_host_that_went_stale_loses_its_series(monkeypatch):
    """QA 第三轮 Required：曾新鲜导出 → 转失联，序列必须从 /metrics 消失。

    只 ``continue`` 跳过采样时，prometheus_client 的 labeled child 会带着最后一次
    读数（如 92%）一直暴露，``GrapeWorkerTmpUsageCritical`` 依旧永久钉住。
    """
    pytest.importorskip("prometheus_client")
    from datetime import datetime, timedelta, timezone

    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs
    from src.domains.runtime import public as rt_public

    fresh = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeFlip", "worker", 92.0, 11, 1024.0, fresh)])
    tmp_usage._collect_node_tmp_metrics()
    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert 'host="nodeFlip"' in body, "新鲜节点应被导出"
    assert tmp_usage._node_ratio_gauge.labels(host="nodeFlip")._value.get() \
        == pytest.approx(0.92)

    # 心跳转失联（超时效窗）→ 已导出的 3 条序列全部摘掉
    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeFlip", "worker", 92.0, 11, 1024.0, stale)])
    tmp_usage._collect_node_tmp_metrics()
    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert 'host="nodeFlip"' not in body, "失联节点的 92% 读数不得继续暴露"
    assert "nodeFlip" not in tmp_usage._exported_node_hosts


def test_host_deleted_from_rows_loses_its_series(monkeypatch):
    """行被整条删除（凭据撤销）同样要摘序列，而不是留最后读数。"""
    pytest.importorskip("prometheus_client")
    from datetime import datetime, timedelta, timezone

    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs
    from src.domains.runtime import public as rt_public

    fresh = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeGone2", "worker", 91.0, 3, 9.0, fresh)])
    tmp_usage._collect_node_tmp_metrics()
    assert 'host="nodeGone2"' in generate_latest(obs.registry).decode("utf-8", "replace")

    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: [])
    tmp_usage._collect_node_tmp_metrics()
    assert 'host="nodeGone2"' not in generate_latest(obs.registry).decode("utf-8", "replace")


def test_host_recovering_after_stale_gap_is_exported_again(monkeypatch):
    """摘序列不得误伤「本轮复活」的 host（remove 先于 set 的顺序保证）。"""
    pytest.importorskip("prometheus_client")
    from datetime import datetime, timedelta, timezone

    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs
    from src.domains.runtime import public as rt_public

    fresh = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeBack", "worker", 95.0, 4, 8.0, fresh)])
    tmp_usage._collect_node_tmp_metrics()
    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeBack", "worker", 95.0, 4, 8.0, stale)])
    tmp_usage._collect_node_tmp_metrics()
    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeBack", "worker", 71.0, 4, 8.0, fresh)])
    tmp_usage._collect_node_tmp_metrics()

    assert 'host="nodeBack"' in generate_latest(obs.registry).decode("utf-8", "replace")
    assert tmp_usage._node_ratio_gauge.labels(host="nodeBack")._value.get() \
        == pytest.approx(0.71)


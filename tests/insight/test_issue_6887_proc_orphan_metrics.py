import pytest

from src.domains.insight.observability import proc_orphan


def test_collect_node_metrics_uses_best_row_per_host(monkeypatch):
    from src.domains.runtime import public as rt_public

    rows = [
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
    proc_orphan._collect_node_metrics()


def test_local_snapshot_feeds_local_gauges(monkeypatch):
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
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs

    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert "grape_node_proc_orphan_removed_total" in body
    assert "grape_proc_orphan_kept_total" in body

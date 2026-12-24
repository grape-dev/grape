import pytest

from src.domains.insight.observability import codearts_tasks


def test_collect_node_metrics_uses_best_row_per_host(monkeypatch):
    from src.domains.runtime import public as rt_public

    rows = [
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
    codearts_tasks._collect_node_metrics()


def test_node_series_are_exposed_in_metrics_payload():
    pytest.importorskip("prometheus_client")
    from prometheus_client import generate_latest

    from src.domains.insight import observability as obs

    body = generate_latest(obs.registry).decode("utf-8", "replace")
    assert "grape_node_codearts_tasks_residual_dirs" in body
    assert "grape_node_codearts_tasks_residual_bytes" in body
    assert "grape_codearts_tasks_residual_dirs" in body
    assert "grape_codearts_tasks_residual_bytes" in body


def test_stale_host_is_not_exported(monkeypatch):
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
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "read_all_any",
                        lambda _name: [("nodeX", "worker", 5, 4096.0, None)])
    codearts_tasks._collect_node_metrics()
    assert codearts_tasks._node_dirs_gauge.labels(host="nodeX")._value.get() == 5

    monkeypatch.setattr(rt_public, "read_all_any", lambda _name: [])
    codearts_tasks._collect_node_metrics()
    assert codearts_tasks._node_dirs_gauge.labels(host="nodeX")._value.get() == 0

"""Insight node-policy collector export tests (host series/cardinality)."""
from __future__ import annotations


def test_node_policy_collector_exports_all_worker_series(monkeypatch):
    import datetime
    from prometheus_client import CollectorRegistry, generate_latest
    from src.domains.insight.observability import node_policy
    from src.domains.runtime import public as rt_public

    reg = CollectorRegistry()
    node_policy._gauges = None
    node_policy._exported_hosts = set()
    node_policy.install(reg)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    values = {
        "policy_untrusted_blocked_total": 3,
        "policy_deny_prompt_injection_total": 2,
        "policy_shadow_match_total": 5,
        "policy_tool_denied_total": 1,
        "policy_error_prompt_injection_total": 4,
        "policy_error_command_guard_total": 6,
    }
    rows = [(7, "worker-a", "w", key, val, now) for key, val in values.items()]
    monkeypatch.setattr(
        rt_public, "read_all_any",
        lambda name: rows if name == "runtime_node_policy_metrics_rows" else [])
    try:
        node_policy.collect_node_policy_metrics()
        text = generate_latest(reg).decode()
        assert 'grape_node_policy_untrusted_blocked{host="worker-a"} 3.0' in text
        assert 'grape_node_policy_deny{check="prompt_injection",host="worker-a"} 2.0' in text
        assert 'grape_node_policy_shadow_match{host="worker-a"} 5.0' in text
        assert 'grape_node_policy_tool_denied{host="worker-a"} 1.0' in text
        assert 'grape_node_policy_error{check="prompt_injection",host="worker-a"} 4.0' in text
        assert 'grape_node_policy_error{check="command_guard",host="worker-a"} 6.0' in text
    finally:
        node_policy._gauges = None
        node_policy._exported_hosts = set()


def test_node_policy_named_query_executes_against_sqlite(monkeypatch):
    """The collector's named query must exist and return rows on a real sqlite DB."""
    import contextlib
    import datetime
    import sqlite3

    from prometheus_client import CollectorRegistry, generate_latest
    from src.domains.insight.observability import node_policy
    from src.domains.runtime import public as rt_public

    assert "runtime_node_policy_metrics_rows" in rt_public._ANY_QUERIES
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE runtime_credentials (id INTEGER PRIMARY KEY, name TEXT,"
        " device_name TEXT, status TEXT, last_seen_at TEXT);"
        " CREATE TABLE grape_t_node_metrics (credential_id INTEGER,"
        " metric_key TEXT, metric_value INTEGER, PRIMARY KEY (credential_id, metric_key));"
        " INSERT INTO runtime_credentials VALUES"
        " (7, 'w', 'worker-sqlite', 'active', '" + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "');"
        " INSERT INTO grape_t_node_metrics VALUES (7, 'policy_untrusted_blocked_total', 9);")
    try:
        @contextlib.contextmanager
        def fake_any_cursor(write=False):
            yield con.cursor()

        monkeypatch.setattr(rt_public, "_any_cursor", fake_any_cursor)
        reg = CollectorRegistry()
        node_policy._gauges = None
        node_policy._exported_hosts = set()
        node_policy.install(reg)
        rows = rt_public.read_all_any("runtime_node_policy_metrics_rows")
        assert len(rows) == 1 and rows[0][3] == "policy_untrusted_blocked_total"
        node_policy.collect_node_policy_metrics()
        text = generate_latest(reg).decode()
        assert 'grape_node_policy_untrusted_blocked{host="worker-sqlite"} 9.0' in text
    finally:
        node_policy._gauges = None
        node_policy._exported_hosts = set()
        con.close()


def test_node_policy_collector_sums_same_host_credentials(monkeypatch):
    import datetime
    from prometheus_client import CollectorRegistry, generate_latest
    from src.domains.insight.observability import node_policy
    from src.domains.runtime import public as rt_public

    reg = CollectorRegistry()
    node_policy._gauges = None
    node_policy._exported_hosts = set()
    node_policy.install(reg)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    keys = (
        "policy_untrusted_blocked_total",
        "policy_deny_prompt_injection_total",
        "policy_shadow_match_total",
        "policy_tool_denied_total",
        "policy_error_prompt_injection_total",
        "policy_error_command_guard_total",
    )
    rows = []
    for cred_id, value in ((7, 1), (8, 2)):
        rows.extend(
            (cred_id, "worker-a", "w", key, value, now) for key in keys)
    monkeypatch.setattr(
        rt_public, "read_all_any",
        lambda name: rows if name == "runtime_node_policy_metrics_rows" else [])
    try:
        node_policy.collect_node_policy_metrics()
        text = generate_latest(reg).decode()
        assert 'grape_node_policy_untrusted_blocked{host="worker-a"} 3.0' in text
        assert 'grape_node_policy_deny{check="prompt_injection",host="worker-a"} 3.0' in text
        assert 'grape_node_policy_error{check="command_guard",host="worker-a"} 3.0' in text
    finally:
        node_policy._gauges = None
        node_policy._exported_hosts = set()

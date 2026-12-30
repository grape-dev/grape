import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

LOCAL_RID = 9101
LOCAL_OK_RID = 9102
REMOTE_STALE_RID = 9103
REMOTE_FRESH_RID = 9104
REMOTE_PROBE_FAIL_RID = 9105


def _user():
    return {"id": 1, "username": "admin", "org_id": 0, "role": "admin"}


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _row(rid, name, cid, status, last_seen, healthy, installed, probe_status="pending",
         probe_error="", cred_status=None, cred_pk=None, host="host-a",
         probe_reason=""):
    return (
        rid, name, cid, status, last_seen, name, healthy, 0, 2, "1.0.0",
        None, None, cred_status, cred_pk, host,
        probe_status, 0, "", probe_error, 0, installed, probe_reason,
    )


def _overview(monkeypatch, rows, probe_results):
    from src.domains.insight.routes import dashboard
    from src.domains.runtime import public as rt_public

    monkeypatch.setattr(rt_public, "dashboard_runtime_rows",
                        lambda *a, **k: list(rows), raising=True)
    monkeypatch.setattr(dashboard, "get_probe_results",
                        lambda: dict(probe_results), raising=True)
    monkeypatch.setattr(rt_public, "get_health_score",
                        lambda *a, **k: {}, raising=True)
    return dashboard.get_ops_overview(repo="", user=_user())


def _assert_counts_consistent(runtimes):
    items = runtimes["list"]
    assert runtimes["total"] == len(items)
    assert runtimes["online"] == sum(1 for r in items if r["status"] == "online")
    assert runtimes["offline"] == sum(1 for r in items if r["status"] == "offline")
    assert runtimes["online"] + runtimes["offline"] == runtimes["total"]
    assert sum(runtimes["by_mode"].values()) == runtimes["online"]


def test_local_engine_not_installed_counts_offline(monkeypatch):
    rows = [_row(LOCAL_RID, "hermes", 0, "offline", _iso(0.2), healthy=0, installed=0,
                 probe_status="skip", probe_error="not installed")]
    probe = {"hermes": {"status": "skip", "latency": 0, "last_probe": _iso(0.2),
                        "error": "not installed"}}

    runtimes = _overview(monkeypatch, rows, probe)["runtimes"]

    assert runtimes["total"] == 1
    assert runtimes["online"] == 0
    assert runtimes["offline"] == 1
    only = runtimes["list"][0]
    assert only["status"] == "offline"
    assert only["health"] == "offline"
    assert only["probe_error"] == "not installed"
    _assert_counts_consistent(runtimes)


def test_local_engine_healthy_counts_online(monkeypatch):
    rows = [_row(LOCAL_OK_RID, "hermes", 0, "online", _iso(0.1), healthy=1, installed=1,
                 probe_status="ok")]
    probe = {"hermes": {"status": "ok", "latency": 0.4, "last_probe": _iso(0.1), "error": ""}}

    runtimes = _overview(monkeypatch, rows, probe)["runtimes"]

    assert runtimes["online"] == 1
    assert runtimes["offline"] == 0
    only = runtimes["list"][0]
    assert only["status"] == "online"
    assert only["health"] == "idle"
    _assert_counts_consistent(runtimes)


def test_remote_heartbeat_timeout_unchanged(monkeypatch):
    rows = [_row(REMOTE_STALE_RID, "hermes-remote", 7, "online", _iso(10),
                 healthy=1, installed=1, probe_status="ok",
                 cred_status="active", cred_pk=7)]
    from src.domains.runtime.public import derive_runtime_health
    assert derive_runtime_health("online", rows[0][4]) == "recently_lost"

    runtimes = _overview(monkeypatch, rows, {})["runtimes"]

    assert runtimes["online"] == 0
    assert runtimes["offline"] == 1
    only = runtimes["list"][0]
    assert only["status"] == "offline"
    assert only["health"] == "recently_lost"
    _assert_counts_consistent(runtimes)


def test_mixed_runtimes_stay_consistent(monkeypatch):
    rows = [
        _row(LOCAL_RID, "hermes", 0, "offline", _iso(0.2), healthy=0, installed=0,
             probe_status="failed", probe_error="not installed"),
        _row(LOCAL_OK_RID, "codex", 0, "online", _iso(0.1), healthy=1, installed=1,
             probe_status="ok"),
        _row(REMOTE_FRESH_RID, "hermes-remote", 8, "online", _iso(0.05), healthy=1,
             installed=1, probe_status="ok", cred_status="active", cred_pk=8),
        _row(REMOTE_STALE_RID, "codex-remote", 9, "online", _iso(10), healthy=1,
             installed=1, probe_status="ok", cred_status="active", cred_pk=9),
        _row(REMOTE_PROBE_FAIL_RID, "opencode-remote", 10, "online", _iso(0.05),
             healthy=1, installed=1, probe_status="failed",
             probe_error="spawn failed", cred_status="active", cred_pk=10),
    ]
    probe = {
        "hermes": {"status": "skip", "latency": 0, "last_probe": _iso(0.2),
                   "error": "not installed"},
        "codex": {"status": "ok", "latency": 0.3, "last_probe": _iso(0.1), "error": ""},
    }

    runtimes = _overview(monkeypatch, rows, probe)["runtimes"]

    by_id = {r["id"]: r for r in runtimes["list"]}
    assert by_id[LOCAL_RID]["status"] == "offline"
    assert by_id[LOCAL_OK_RID]["status"] == "online"
    assert by_id[REMOTE_FRESH_RID]["status"] == "online"
    assert by_id[REMOTE_STALE_RID]["status"] == "offline"
    assert by_id[REMOTE_PROBE_FAIL_RID]["status"] == "offline"
    assert runtimes["total"] == 5
    assert runtimes["online"] == 2
    assert runtimes["offline"] == 3
    _assert_counts_consistent(runtimes)


def test_local_unconditional_online_bubble_is_gone():
    here = os.path.dirname(os.path.abspath(__file__))
    src = open(os.path.join(here, "..", "..", "src", "domains", "insight",
                            "routes", "dashboard.py"), encoding="utf-8").read()
    assert '(cid or 0) == 0 or base_health == "online"' not in src
    assert 'runtimes_online = sum(1 for _rt in runtime_list' in src
    assert "engine_claimable_ok" in src


def test_probe_gate_maps_probe_status_to_backend_state():
    from src.domains.runtime.public import probe_blocks_backend

    assert probe_blocks_backend("hermes", "skip", "not installed") is True
    assert probe_blocks_backend("hermes", "failed", "") is True
    assert probe_blocks_backend("hermes", "spawn_failed", "spawn error") is True
    assert probe_blocks_backend("hermes", "pending", "") is False
    assert probe_blocks_backend("hermes", "ok", "") is False
    assert probe_blocks_backend("not-a-real-engine", "failed", "") is False
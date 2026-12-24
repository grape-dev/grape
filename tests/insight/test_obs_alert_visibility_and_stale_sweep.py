
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.observability import alerts as al

UID = 9911
REPO = "gitcode:org/alert-scope-mine"
DEV_DIM = "runtime:987654"


def _insight_uses_external_dsn() -> bool:
    try:
        from src.kernel import db_registry
        return bool(db_registry.uses_own_dsn("insight"))
    except Exception:
        return True


pytestmark = pytest.mark.skipif(
    _insight_uses_external_dsn(),
    reason="insight 域指向外部库：本用例会写/删 obs_alert_events，绝不在非测试库上跑")

_INSERTED: list = []


def _pair():
    from src.kernel.owner_db import db_pair
    return db_pair("insight")


def _clean():
    db, db_lock = _pair()
    with db_lock:
        c = db.cursor()
        for _id in list(_INSERTED):
            try:
                c.execute("DELETE FROM obs_alert_events WHERE id=?", (_id,))
            except Exception:
                pass
        _INSERTED.clear()
        try:
            c.execute("DELETE FROM user_repos WHERE user_id=?", (UID,))
        except Exception:
            pass
        db.commit()


def _event(rule_id, dim_key, repo_key, status, last_seen, severity="warning", level="user"):
    db, db_lock = _pair()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO obs_alert_events (rule_id, rule_name, level, severity, status, source, metric,"
            " value, threshold, dim_key, repo_key, first_fired_at, last_seen_at, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rule_id, f"rule_{rule_id}", level, severity, status, "metric", "cpu", 90.0, 80.0,
             dim_key, repo_key, last_seen, last_seen, last_seen, last_seen),
        )
        try:
            _INSERTED.append(int(getattr(c, "lastrowid", 0) or 0))
        except Exception:
            pass
        db.commit()


@pytest.fixture(autouse=True)
def _isolate():
    _clean()
    yield
    _clean()


def _user():
    return {"id": UID, "username": "alert-scope-user", "org_id": "", "role": "member"}


def test_repo_view_keeps_device_events(monkeypatch):
    now = datetime.now(timezone.utc).isoformat()
    _event(1, f"repo:{REPO}", REPO, "firing", now)
    _event(2, DEV_DIM, "", "firing", now)

    from src.domains.insight.observability import overview as ov
    monkeypatch.setattr(ov, "visible_repo_keys", lambda user: [REPO])
    monkeypatch.setattr(al, "visible_runtime_dim_keys", lambda user, repos: [DEV_DIM])
    rows = al.list_events(_user(), status="firing", limit=50, repo=REPO)
    dims = {r["dim_key"] for r in rows}
    assert f"repo:{REPO}" in dims
    assert DEV_DIM in dims, "repo 视图把设备维度事件丢掉了"
    by_dim = {r["dim_key"]: r for r in rows}
    assert by_dim[DEV_DIM]["scope_kind"] == "device"
    assert by_dim[f"repo:{REPO}"]["scope_kind"] == "repo"


def test_summary_matches_repo_scoped_events(monkeypatch):
    from src.domains.insight.routes.observability import obs_alerts

    now = datetime.now(timezone.utc).isoformat()
    _event(3, f"repo:{REPO}", REPO, "firing", now)
    _event(4, "repo:gitcode:org/alert-invisible", "gitcode:org/alert-invisible", "firing", now)

    from src.domains.insight.observability import overview as ov
    monkeypatch.setattr(ov, "visible_repo_keys", lambda user: [REPO])
    monkeypatch.setattr(al, "visible_runtime_dim_keys", lambda user, repos: [])
    out = obs_alerts(status="", limit=50, repo=REPO, user=_user())
    assert out["summary"]["firing"] == len([e for e in out["events"] if e["status"] == "firing"])
    assert out["summary"]["firing"] == 1, out["summary"]
    assert all(e["repo_key"] == REPO for e in out["events"])


def test_owned_managed_repo_fallback(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.mgmt import public as mgmt_public

    monkeypatch.setattr(mgmt_public, "get_user_repos", lambda uid: [])
    monkeypatch.setattr(mgmt_public, "list_owned_managed_repos",
                        lambda names: [REPO] if "alert-scope-user" in (names or []) else [])
    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: True)

    assert REPO in ov.visible_repo_keys(_user())
    monkeypatch.setattr(mgmt_public, "is_org_personal", lambda org: False)
    u = dict(_user(), org_id="0")
    assert REPO in ov.visible_repo_keys(u), "org_id='0' 会话走了团队隔离,兜底失效"


def test_summary_independent_of_status_and_limit(monkeypatch):
    from src.domains.insight.observability import overview as ov
    from src.domains.insight.routes.observability import obs_alerts

    now = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(ov, "visible_repo_keys", lambda user: [REPO])
    monkeypatch.setattr(al, "visible_runtime_dim_keys", lambda user, repos: [])
    for i in range(3):
        _event(20 + i, f"repo:{REPO}", REPO, "firing", now)
    _event(30, f"repo:{REPO}", REPO, "resolved", now)

    a = obs_alerts(status="resolved", limit=50, repo=REPO, user=_user())
    assert a["summary"]["firing"] == 3, a["summary"]
    assert all(e["status"] == "resolved" for e in a["events"])
    b = obs_alerts(status="", limit=1, repo=REPO, user=_user())
    assert b["summary"]["firing"] == 3, b["summary"]
    assert len(b["events"]) == 1
    assert set(a["summary"]["by_severity"]) == set(al._policy.SEVERITIES), a["summary"]["by_severity"]


def test_scope_kind_uses_dim_prefix_even_with_repo_key(monkeypatch):
    from src.domains.insight.observability import overview as ov

    now = datetime.now(timezone.utc).isoformat()
    _event(40, DEV_DIM, REPO, "firing", now)
    monkeypatch.setattr(ov, "visible_repo_keys", lambda user: [REPO])
    monkeypatch.setattr(al, "visible_runtime_dim_keys", lambda user, repos: [DEV_DIM])
    rows = al.list_events(_user(), status="firing", limit=50, repo=REPO)
    hit = [r for r in rows if r["dim_key"] == DEV_DIM]
    assert hit and hit[0]["scope_kind"] == "device", rows


def test_sweep_skips_stale_when_evaluator_stalled(monkeypatch):
    from src.domains.runtime import public as rt_public

    now = datetime.now(timezone.utc)
    very_old = (now - timedelta(hours=30)).isoformat()
    _event(50, f"repo:{REPO}", REPO, "firing", very_old)
    _event(51, f"repo:gitcode:org/alert-other", "gitcode:org/alert-other", "firing", very_old)
    monkeypatch.setattr(rt_public, "credential_ids_any", lambda: [])

    out = al.resolve_stale_events(now=now, max_stale_sec=6 * 3600)
    assert out["stale"] == 0 and out["skipped"] == 2, out

    from src.kernel.owner_db import db_pair
    db, lock = db_pair("insight")
    with lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM obs_alert_events WHERE status='firing'")
        assert int(c.fetchone()[0]) == 2


def test_sweep_ignores_platform_level(monkeypatch):
    from src.domains.runtime import public as rt_public

    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=10)).isoformat()
    _event(60, "platform:db_pool", "", "firing", old, level="platform")
    _event(61, f"repo:{REPO}", REPO, "firing", old)
    _event(62, "repo:gitcode:org/alert-fresh", "gitcode:org/alert-fresh", "firing",
           now.isoformat())
    monkeypatch.setattr(rt_public, "credential_ids_any", lambda: [])

    out = al.resolve_stale_events(now=now, max_stale_sec=6 * 3600)
    assert out["stale"] == 1, out

    from src.kernel.owner_db import db_pair
    db, lock = db_pair("insight")
    with lock:
        c = db.cursor()
        c.execute("SELECT level, status FROM obs_alert_events WHERE rule_id=60")
        assert c.fetchone() == ("platform", "firing")


def test_stale_sweep_resolves_orphan_and_stale(monkeypatch):
    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    old = (now - timedelta(hours=10)).isoformat()
    _event(5, "runtime:424242", "", "firing", fresh)
    _event(6, f"repo:{REPO}", REPO, "firing", old)
    _event(7, "repo:gitcode:org/alert-alive", "gitcode:org/alert-alive", "firing", fresh)

    from src.domains.runtime import public as rt_public
    monkeypatch.setattr(rt_public, "credential_ids_any",
                        lambda: [(424343, "active")])

    out = al.resolve_stale_events(now=now, max_stale_sec=6 * 3600)
    assert out["orphan"] == 1, out
    assert out["stale"] == 1, out

    db, db_lock = _pair()
    with db_lock:
        c = db.cursor()
        c.execute("SELECT dim_key, status FROM obs_alert_events ORDER BY id")
        rows = dict(c.fetchall())
    assert rows["runtime:424242"] == "resolved"
    assert rows[f"repo:{REPO}"] == "resolved"
    assert rows["repo:gitcode:org/alert-alive"] == "firing"

def test_sweep_skips_slo_source(monkeypatch):
    from src.domains.runtime import public as rt_public

    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=10)).isoformat()
    _event(70, "slo:3", REPO, "firing", old)
    _event(71, f"repo:{REPO}", REPO, "firing", old)
    _event(72, "repo:gitcode:org/alert-fresh2", "gitcode:org/alert-fresh2", "firing", now.isoformat())
    from src.kernel.owner_db import db_pair
    db, lock = db_pair("insight")
    with lock:
        c = db.cursor()
        c.execute("UPDATE obs_alert_events SET source='slo' WHERE rule_id=70")
        db.commit()
    monkeypatch.setattr(rt_public, "credential_ids_any", lambda: [])

    out = al.resolve_stale_events(now=now, max_stale_sec=6 * 3600)
    assert out["stale"] == 1 and out["total"] == 1, out
    with lock:
        c = db.cursor()
        c.execute("SELECT status FROM obs_alert_events WHERE rule_id=70")
        assert c.fetchone()[0] == "firing"


def test_sweep_update_is_chunked(monkeypatch):
    from src.domains.runtime import public as rt_public

    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=10)).isoformat()
    for i in range(60):
        _event(100 + i, f"runtime:{500000 + i}", "", "firing", old)
    monkeypatch.setattr(rt_public, "credential_ids_any", lambda: [])
    monkeypatch.setattr(al, "_SWEEP_UPDATE_CHUNK", 25)

    out = al.resolve_stale_events(now=now, max_stale_sec=6 * 3600)
    assert out["total"] == 60, out
    from src.kernel.owner_db import db_pair
    db, lock = db_pair("insight")
    with lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM obs_alert_events WHERE status='firing'")
        assert int(c.fetchone()[0]) == 0

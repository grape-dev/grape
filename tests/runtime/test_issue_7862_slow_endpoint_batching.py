"""Issue #7862: slow endpoint batching and single-flight regression.

Covers the hot-path query convergence for the slow settings/engines/runtime
endpoints: batch health scores and tags for agent-runtimes, single-runtime
detail skipping device assembly, cached engines meta payload, batch instance
names for machine-health, and single-flight local runtime probe refresh.
"""
import os
import sys
import threading
import time

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", ".."))
os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(ROOT, "data", "test_issue_7862.db"))
os.environ["DEVOPS_DB_BACKEND"] = "sqlite"
for _k in ("DEVOPS_DB_HOST", "DEVOPS_DB_PORT", "DEVOPS_DB_USER",
           "DEVOPS_DB_PASSWORD", "DEVOPS_DB_NAME"):
    os.environ.pop(_k, None)

import pytest

from src.api.db_setup import init_database
from src.kernel.session_manager import db, db_lock

init_database()

_ORG_PERSONAL = 987601
_USER_ID = 9876
_USER_NAME = "t7862user"


@pytest.fixture(autouse=True)
def _seed():
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 't7862-%')")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't7862-%'")
        c.execute("DELETE FROM organization WHERE id=?", (_ORG_PERSONAL,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        c.execute("INSERT INTO organization (id, name, slug, owner_id, is_personal) "
                  "VALUES (?,?,?,?,1)",
                  (_ORG_PERSONAL, "t7862-personal", "t7862-personal", _USER_ID))
        c.execute("INSERT OR IGNORE INTO grape_accounts (id, username) VALUES (?,?)",
                  (_USER_ID, _USER_NAME))
        db.commit()
    yield
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM engine_capabilities WHERE runtime_id IN "
                  "(SELECT id FROM agent_runtimes WHERE name LIKE 't7862-%')")
        c.execute("DELETE FROM agent_runtimes WHERE name LIKE 't7862-%'")
        c.execute("DELETE FROM organization WHERE id=?", (_ORG_PERSONAL,))
        c.execute("DELETE FROM grape_accounts WHERE id=?", (_USER_ID,))
        db.commit()


def _user():
    return {"id": _USER_ID, "username": _USER_NAME, "auth_type": "jwt",
            "org_id": _ORG_PERSONAL}


def _insert_local_runtimes(names=("t7862-engine-a", "t7862-engine-b")):
    ids = []
    with db_lock:
        c = db.cursor()
        for name in names:
            c.execute(
                "INSERT INTO agent_runtimes (credential_id, name, display_name, "
                "installed, healthy, scope, owner_id, org_id, status) "
                "VALUES (0,?,?,1,1,'global','','', 'online')",
                (name, name))
            ids.append(c.lastrowid)
        db.commit()
    return ids


def test_agent_runtimes_uses_batched_health_and_tags(monkeypatch):
    from src.domains.mgmt.routes.settings import get_agent_runtimes
    import src.domains.runtime.public as rt_public

    ids = _insert_local_runtimes()
    seen = {}

    def _fake_scores(runtime_ids, force_refresh=False):
        seen["health_ids"] = sorted(int(i) for i in runtime_ids)
        return {int(i): {"health_score": 88, "total_tasks": 5, "failed_tasks": 1,
                         "failed_tasks_effective": 0, "consecutive_failures": 0,
                         "heartbeat_alive": True, "last_failure_at": "",
                         "health_abnormal": False, "health_reason": ""}
                for i in runtime_ids}

    def _fake_caps(runtime_ids):
        seen["cap_ids"] = sorted(int(i) for i in runtime_ids)
        return {int(i): [("role-a", 1, 1)] for i in runtime_ids}

    monkeypatch.setattr(rt_public, "get_health_scores", _fake_scores)
    monkeypatch.setattr(rt_public, "engine_cap_flags_batch", _fake_caps)
    monkeypatch.setattr(rt_public, "get_health_score",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("single read")))

    out = get_agent_runtimes(user=_user())
    by_id = {r["id"]: r for r in out["runtimes"]}
    assert set(by_id) >= set(ids)
    for rid in ids:
        assert by_id[rid]["health_score"] == 88
        assert [t["tag"] for t in by_id[rid]["tags"]] == ["role-a"]
    assert set(ids) <= set(seen["health_ids"])
    assert set(ids) <= set(seen["cap_ids"])


def test_agent_runtime_detail_skips_device_assembly(monkeypatch):
    from src.domains.mgmt.routes import settings
    import src.domains.runtime.public as rt_public

    rid = _insert_local_runtimes(("t7862-detail",))[0]
    monkeypatch.setattr(rt_public, "get_health_scores",
                        lambda runtime_ids, force_refresh=False: {
                            int(i): {"health_score": 100} for i in runtime_ids})
    monkeypatch.setattr(rt_public, "engine_cap_flags_batch",
                        lambda runtime_ids: {int(i): [] for i in runtime_ids})
    monkeypatch.setattr(settings, "_build_runtime_devices",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("detail must not assemble devices")))

    got = settings.get_agent_runtime_detail(rid, user=_user())
    assert got["id"] == rid


def test_engines_meta_payload_cached(monkeypatch):
    from src.domains.mgmt.routes import engines

    calls = {"all": 0}

    class _Reg:
        invalid = {}

        def all(self):
            calls["all"] += 1
            return {"opencode": {"aliases": [], "protocol": "acp",
                                 "display": {"name": "OpenCode", "dot_color": "#111"},
                                 "discover": {"cli": "opencode"},
                                 "probe": {"mode": "none"}, "capabilities": {}}}

        def page_type(self, name):
            return name

    reg = _Reg()
    engines._META_CACHE["reg"] = None
    engines._META_CACHE["payload"] = None
    monkeypatch.setattr(engines, "get_registry", lambda: reg)
    p1 = engines._engines_meta_payload()
    p2 = engines._engines_meta_payload()
    assert p1 is p2
    assert calls["all"] == 1
    assert p1["engines"][0]["canonical"] == "opencode"


def test_machine_health_overview_uses_batch_instance_names(monkeypatch):
    from src.domains.runtime.routes import runtime as runtime_routes
    import src.domains.runtime.engine.health_scorer as hs
    import src.domains.runtime.engine.instances as inst

    monkeypatch.setattr(hs, "get_all_health_scores",
                        lambda force_refresh=False: [
                            {"runtime_id": 11, "health_score": 100},
                            {"runtime_id": 12, "health_score": 90}])
    seen = {}

    def _fake_names(runtime_ids):
        seen["ids"] = sorted(int(i) for i in runtime_ids)
        return {11: "opencode-a", 12: "hermes-b"}

    monkeypatch.setattr(inst, "runtime_instance_names", _fake_names)
    monkeypatch.setattr(inst, "runtime_instance_name",
                        lambda rid: (_ for _ in ()).throw(
                            AssertionError("per-engine instance query")))
    monkeypatch.setattr(runtime_routes, "_attach_dispatch_block", lambda rows: None)

    out = runtime_routes.machine_health_overview(user={"id": 1})
    names = {e["runtime_id"]: e["engine_name"] for e in out["engines"]}
    assert names == {11: "opencode-a", 12: "hermes-b"}
    assert seen["ids"] == [11, 12]


def test_local_probe_refresh_single_flight(monkeypatch):
    import src.domains.mgmt.user.local_runtimes as lr
    import src.domains.runtime.public as rt_public

    monkeypatch.setattr(rt_public, "local_engine_recognition_disabled", lambda: False)
    calls = {"n": 0}

    def _once():
        calls["n"] += 1
        time.sleep(0.1)
        return {"probed": [{"name": "t7862-engine-a", "installed": True}],
                "installed": [{"name": "t7862-engine-a", "installed": True}]}

    monkeypatch.setattr(lr, "_probe_and_persist_once", _once)

    results = []
    errors = []

    def _worker():
        try:
            results.append(lr.probe_and_persist_local_runtimes())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    time.sleep(0.02)
    t2.start()
    t1.join()
    t2.join()
    assert not errors
    assert calls["n"] == 1
    assert len(results) == 2
    assert results[0] == results[1]
    assert results[0] is not results[1]
    lr.probe_and_persist_local_runtimes()
    assert calls["n"] == 2


def test_public_get_health_scores_preserves_allow_compute(monkeypatch):
    """CS1-14 回归：public.get_health_scores 单一入口必须接受并透传 allow_compute。"""
    import src.domains.runtime.public as rt_public
    import src.domains.runtime.engine.health_scorer as hs

    seen = {}

    def _impl(ids, force_refresh=False, allow_compute=True):
        seen.update(ids=list(ids), force_refresh=force_refresh,
                    allow_compute=allow_compute)
        return {int(i): None for i in ids}

    monkeypatch.setattr(hs, "get_health_scores", _impl)
    out = rt_public.get_health_scores([1, 2], force_refresh=False, allow_compute=False)
    assert out == {1: None, 2: None}
    assert seen == {"ids": [1, 2], "force_refresh": False, "allow_compute": False}

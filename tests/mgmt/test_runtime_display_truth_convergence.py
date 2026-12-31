from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone


def _now():
    return datetime.now(timezone.utc)


def _mk_credential(scope="global"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", f"dev-{uuid.uuid4().hex[:8]}", "worker",
             "worker", "active", scope, "owner-display", str(uuid.uuid4()),
             _now().isoformat()))
        cid = int(c.lastrowid)
        db.commit()
    return cid


def _mk_runtime(cid, *, status, healthy, installed, last_seen, name="opencode"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO agent_runtimes "
            "(credential_id, name, version, healthy, installed, status, last_seen_at, scope) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (cid, name, "1.0.0", healthy, installed, status, last_seen, "global"))
        rid = int(c.lastrowid)
        db.commit()
    return rid


def _cleanup(cid):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("DELETE FROM agent_runtimes WHERE credential_id=?", (cid,))
        c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def test_device_payload_exposes_status_and_effective_online():
    """设备卡片不能把离线但 healthy=1 的僵尸行显示成在线/生效。"""
    import time as _time

    from src.domains.mgmt.routes.settings import _build_cred_map, _build_runtime_devices
    from src.kernel.session_manager import db, db_lock

    cid = _mk_credential()
    now_dt = _now()
    try:
        zombie = _mk_runtime(cid, status="offline", healthy=1, installed=1,
                             last_seen=(now_dt - timedelta(days=9)).isoformat(),
                             name="zombie-engine")
        online = _mk_runtime(cid, status="online", healthy=1, installed=1,
                             last_seen=(now_dt - timedelta(seconds=5)).isoformat(),
                             name="online-engine")
        stale_online = _mk_runtime(cid, status="online", healthy=1, installed=1,
                                   last_seen=(now_dt - timedelta(minutes=20)).isoformat(),
                                   name="stale-online-engine")
        cred_map = _build_cred_map(db, db_lock)
        devices = _build_runtime_devices(
            db, db_lock, cred_map, lambda *a, **k: True, set(), [], _time.time())
        dev = next(d for d in devices if d["credential_id"] == cid)
        by_id = {r["id"]: r for r in dev["runtimes"]}

        assert by_id[zombie]["status"] == "offline"
        assert by_id[zombie]["health"] == "about_to_gc"
        assert by_id[zombie]["effective"] is False

        assert by_id[online]["status"] == "online"
        assert by_id[online]["health"] == "online"
        assert by_id[online]["effective"] is True

        # status 仍为 online 但心跳过期：派生 health=recently_lost，不算生效
        assert by_id[stale_online]["health"] == "recently_lost"
        assert by_id[stale_online]["effective"] is False
    finally:
        _cleanup(cid)


def test_count_online_engines_matches_device_truth():
    """管理台在线引擎数与设备卡片同口径：排除心跳过期的 status=online 僵尸行。"""
    from src.domains.runtime.public import count_online_engines_by_credential

    cid = _mk_credential()
    now_dt = _now()
    try:
        _mk_runtime(cid, status="online", healthy=1, installed=1,
                    last_seen=(now_dt - timedelta(seconds=5)).isoformat(),
                    name="fresh-online")
        _mk_runtime(cid, status="online", healthy=1, installed=1,
                    last_seen=(now_dt - timedelta(minutes=20)).isoformat(),
                    name="stale-online")
        _mk_runtime(cid, status="offline", healthy=1, installed=1,
                    last_seen=(now_dt - timedelta(days=9)).isoformat(),
                    name="offline-healthy")
        _mk_runtime(cid, status="online", healthy=0, installed=1,
                    last_seen=(now_dt - timedelta(seconds=5)).isoformat(),
                    name="unhealthy-online")

        counts = count_online_engines_by_credential()
        assert counts.get(cid, 0) == 1
    finally:
        _cleanup(cid)


def test_template_available_for_task_requires_bound_engine():
    """effective_status 保持治理态；available_for_task 叠加引擎绑定事实。"""
    from src.domains.mgmt.sandbox_template_model import apply_template_model

    base = {
        "source_status": "ready",
        "review_status": "published",
        "probe_status": "ok",
        "enabled": 1,
        "engines": "[]",
    }
    unbound = apply_template_model(base)
    assert unbound["effective_status"] == "published"
    assert unbound["engine_count"] == 0
    assert unbound["engines_bound"] is False
    assert unbound["available_for_task"] is False

    bound = apply_template_model({**base, "engines": '["hermes"]'})
    assert bound["engine_count"] == 1
    assert bound["engines_bound"] is True
    assert bound["available_for_task"] is True

    partial = apply_template_model(
        {**base, "probe_status": "partial", "engines": '["hermes"]'})
    assert partial["effective_status"] == "published"
    assert partial["available_for_task"] is True
    assert partial["probe_status"] == "partial"

    # 未提供 engines 字段的旧调用保持既有判定，不凭空判不可用
    legacy = apply_template_model({k: v for k, v in base.items() if k != "engines"})
    assert legacy["available_for_task"] is True
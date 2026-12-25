import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.domains.mgmt.routes import settings as st

ROOT = Path(__file__).resolve().parents[2]
ADMIN = {"id": 9, "username": "console-admin", "token_type": "admin"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _cleanup(provider_ids=(), credential_ids=(), names=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        for pid in provider_ids:
            if not pid:
                continue
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        for cid in credential_ids:
            if not cid:
                continue
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        for name in names:
            c.execute("SELECT id FROM runtime_credentials WHERE name=?", (name,))
            row = c.fetchone()
            if row:
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (row[0],))
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (row[0],))
        db.commit()


def _mk_credential(owner="owner-u", scope="global", platform="cubesandbox",
                   last_seen_at=None):
    from src.kernel.session_manager import db, db_lock
    _name = f"p14-{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", _name, "sandbox", platform, "active",
             scope, owner, str(uuid.uuid4()), last_seen_at or _now()))
        cid = int(c.lastrowid)
        db.commit()
    return cid, _name


def _mk_provider(platform="cubesandbox", runtime_credential_id=0, name="p14-provider"):
    from src.kernel.session_manager import db, db_lock
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_config "
            "(id, name, platform, endpoint, api_key_enc, extra_config, enabled, "
            "max_sandboxes, runtime_credential_id, provider_uid, template_governance, "
            "created_at, updated_at, updated_by, validation_status, validation_error, "
            "validated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, name, platform, f"https://{platform}.test", "enc:key", "{}", 1,
             10, int(runtime_credential_id or 0), str(uuid.uuid4()), "review",
             now, now, "tester", "", "", ""))
        db.commit()
    return pid


def _bind(pid, cid, role="primary"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, int(cid), role, "tester", _now()))
        db.commit()


def _mk_template(pid, engines=("claude",), probe_status="ok"):
    from src.kernel.session_manager import db, db_lock
    tid = f"tpl-{uuid.uuid4().hex[:12]}"
    now = _now()
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_templates "
            "(id, provider_id, name, template_id, engines, probe_status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (tid, pid, "p14-tpl", f"tmpl-{uuid.uuid4().hex[:8]}",
             json.dumps([{"engine": e} for e in engines]), probe_status, now, now))
        db.commit()
    return tid


class _Body:
    def __init__(self, **kw):
        self.name = kw.get("name", "p14-template")
        self.provider = kw.get("provider", "")
        self.template_id = kw.get("template_id", "tmpl-p14")
        self.provider_id = kw.get("provider_id", "")
        self.alias = kw.get("alias", "")
        self.description = kw.get("description", "")
        self.engines = kw.get("engines", "[]")
        self.preinstalled = kw.get("preinstalled", "{}")
        self.disk_size_mb = kw.get("disk_size_mb", 0)
        self.enabled = kw.get("enabled", 1)


def _patch_worker_calls(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    monkeypatch.setattr(
        "src.domains.mgmt.admin.global_workers_support._require_worker_executor",
        lambda *a, **k: None)
    monkeypatch.setattr(st, "_enqueue_template_check", lambda *a, **k: None)
    monkeypatch.setattr(
        mgmt_public, "run_sandbox_worker_job",
        lambda *a, **k: {"ok": True, "job_id": "job-p14",
                         "result": {"status": "ok", "error": "",
                                    "scanned": 1, "valid": 1, "added": 0,
                                    "updated": 0, "disabled": 0}})
    monkeypatch.setattr(
        mgmt_public, "enqueue_sandbox_worker_job", lambda *a, **k: "job-health-p14")
    monkeypatch.setattr(
        mgmt_public, "get_sandbox_worker_job",
        lambda jid: {"status": "succeeded", "result": {"healthy": True, "reason": ""}})


def test_mapping_only_provider_owner_can_use_scan_check_health_and_create_template(monkeypatch):
    from src.domains.runtime import public as rt_public
    cid, cname = _mk_credential(owner="p14-owner", scope="user")
    pid = _mk_provider(runtime_credential_id=0)
    _bind(pid, cid, "primary")
    user = {"id": 7, "username": "p14-owner", "token_type": "user"}
    _patch_worker_calls(monkeypatch)
    monkeypatch.setattr(
        rt_public, "list_runtime_credentials",
        lambda *_a, **_k: [{"id": cid, "name": cname, "last_seen_at": _now(),
                            "status": "active", "scope": "user"}])
    try:
        created = st.create_sandbox_template(
            _Body(provider_id=pid, name="p14-tpl", template_id="tmpl-p14"), user=user)
        assert created["status"] == "created"
        scan = st.scan_sandbox_templates(pid, user=user)
        assert scan["executor"] == "worker"
        check = st.check_sandbox_template(created["id"], user=user)
        assert check["status"] == "ok"
        health = st.health_sandbox_provider(pid, user=user)
        assert health["healthy"] is True, health
        assert st._provider_visible_to_user(pid, user) is True
        assert st._provider_config_owner_visible(pid, user) is True
        from src.domains.mgmt.provider_credential_ref import resolve_provider_credential_id
        from src.domains.mgmt.routes import devbox as devbox_routes
        assert resolve_provider_credential_id(pid) == cid
        assert st._sb_provider_credential_id(pid) == cid
        devbox_pid, devbox_state = devbox_routes._provider_row_for_credential(cid)
        assert devbox_pid == pid
        assert devbox_state["validation_status"] == ""
    finally:
        _cleanup(provider_ids=(pid,), credential_ids=(cid,))


def test_resolver_prefers_primary_mapping_over_legacy_column(monkeypatch):
    from src.domains.runtime import public as rt_public
    owner_cid, owner_name = _mk_credential(owner="p14-owner", scope="global")
    other_cid, other_name = _mk_credential(owner="someone-else", scope="global")
    pid = _mk_provider(runtime_credential_id=other_cid)
    _bind(pid, owner_cid, "primary")
    user = {"id": 7, "username": "p14-owner", "token_type": "user"}
    _patch_worker_calls(monkeypatch)
    monkeypatch.setattr(
        rt_public, "list_runtime_credentials",
        lambda *_a, **_k: [{"id": owner_cid, "name": owner_name,
                            "last_seen_at": _now(), "status": "active",
                            "scope": "global"},
                           {"id": other_cid, "name": other_name,
                            "last_seen_at": _now(), "status": "active",
                            "scope": "global"}])
    try:
        assert st._sb_provider_credential_id(pid) == owner_cid
        assert st.health_sandbox_provider(pid, user=user)["healthy"] is True
        from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory
        data = admin_list_sandbox_inventory(admin=ADMIN)
        row = [p for p in data["providers"] if p["provider_id"] == pid][0]
        assert row["primary_credential_id"] == owner_cid
    finally:
        _cleanup(provider_ids=(pid,), credential_ids=(owner_cid, other_cid))


def test_cube_engine_fallback_is_not_applied(monkeypatch):
    import src.domains.contracts.runtime_credentials_contract as rcc
    import src.domains.contracts.sandbox_jobs_contract as sjc
    import src.domains.contracts.sandbox_provider_contract as spc

    cube_cid, cube_name = _mk_credential(owner="cube-owner", scope="global",
                                         platform="cubesandbox")
    dbx_cid, dbx_name = _mk_credential(owner="dbx-owner", scope="global",
                                       platform="devbox")
    cube_pid = _mk_provider(platform="cubesandbox", runtime_credential_id=cube_cid)
    dbx_pid = _mk_provider(platform="devbox", runtime_credential_id=dbx_cid)
    _bind(cube_pid, cube_cid, "primary")
    _bind(dbx_pid, dbx_cid, "primary")
    _mk_template(cube_pid, engines=("claude", "codex"))
    _mk_template(dbx_pid, engines=("claude", "codex"))
    creds = [
        {"id": cube_cid, "name": cube_name, "last_seen_at": _now(),
         "status": "active", "scope": "global", "device_name": ""},
        {"id": dbx_cid, "name": dbx_name, "last_seen_at": _now(),
         "status": "active", "scope": "global", "device_name": ""},
    ]
    monkeypatch.setattr(rcc, "list_runtime_credentials", lambda: creds)
    monkeypatch.setattr(sjc, "count_online_engines_by_credential", lambda: {})
    monkeypatch.setattr(spc, "cloud_sandboxes_capacity_count", lambda *_a, **_k: 0)
    try:
        from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory
        data = admin_list_sandbox_inventory(admin=ADMIN)
        workers = {int(w["credential_id"]): w for w in data["workers"]}
        assert workers[cube_cid]["online_engines"] == 0, workers[cube_cid]
        assert workers[cube_cid]["worker_state"] == "online", workers[cube_cid]
        assert workers[dbx_cid]["online_engines"] == 2, workers[dbx_cid]
    finally:
        _cleanup(provider_ids=(cube_pid, dbx_pid),
                 credential_ids=(cube_cid, dbx_cid))


def test_dangling_mapping_is_not_a_normal_worker_and_user_api_hides_numeric_id(monkeypatch):
    dangling = 987654321
    pid = _mk_provider(platform="cubesandbox", runtime_credential_id=0)
    _bind(pid, dangling, "primary")
    try:
        from src.domains.mgmt.admin.global_workers_routes import admin_list_sandbox_inventory
        data = admin_list_sandbox_inventory(admin=ADMIN)
        rows = [p for p in data["providers"] if p["provider_id"] == pid]
        assert rows, "悬空 Provider 必须留在管理台待修复桶"
        assert rows[0]["credential_ref_state"] == "missing"
        worker = [w for w in data["workers"] if w["provider_id"] == pid][0]
        assert worker["credential_ref_state"] == "missing"
        assert worker["worker_state"] == "missing"
        assert worker["worker_available"] is False
        assert worker["orphan"] is True
        assert worker["name"] == ""
        assert str(dangling) not in json.dumps(worker.get("name") or "")
        assert worker["online_engines"] == 0
        assert worker["active_sandboxes"] == 0, "悬空映射不得计入容量"

        out = st.list_sandbox_providers(
            page=1, page_size=200,
            user={"id": 7, "username": "plain-user", "token_type": "user"})
        prow = [r for r in out["providers"] if r["id"] == pid][0]
        assert prow["runtime_credential_id"] == 0
        assert prow["credential_ref_state"] == "missing"
        assert str(dangling) not in json.dumps(out)
    finally:
        _cleanup(provider_ids=(pid,))


def test_resolver_is_defined_once_in_neutral_module():
    neutral = (ROOT / "src/domains/mgmt/provider_credential_ref.py").read_text(encoding="utf-8")
    assert "def resolve_provider_credential_id(" in neutral
    assert "def resolve_provider_credential_ids(" in neutral
    assert "global_workers" not in neutral
    assert "mgmt.admin" not in neutral
    assert "mgmt.routes" not in neutral
    assert "role='primary'" in neutral
    for rel in ("src/domains/mgmt/admin/sandbox_providers.py",
                "src/domains/mgmt/routes/settings.py",
                "src/domains/mgmt/routes/devbox.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "def resolve_provider_credential_id" not in text, rel
        assert "def resolve_provider_credential_ids" not in text, rel
        assert "provider_credential_ref" in text, f"{rel} 未调用中立解析器"
    provider_table = (
        ROOT / "src/api/frontend/app/src/views/components/ProviderTable.vue").read_text(
        encoding="utf-8")
    assert "p.credential_ref_state === 'missing'" in provider_table


def _devbox_provider_with_relay(cid: int, name="devbox-audit") -> str:
    from src.kernel.session_manager import db, db_lock

    pid = _mk_provider(platform="devbox", runtime_credential_id=0, name=name)
    extra = json.dumps({"relay_key_id": "relay-k1", "relay_key_name": "relay-name-1"})
    with db_lock:
        c = db.cursor()
        c.execute("UPDATE grape_t_sandbox_provider_config SET extra_config=? WHERE id=?",
                  (extra, pid))
        db.commit()
    _bind(pid, cid, "primary")
    return pid


def test_devbox_mapping_only_extra_config_revoke_purge_and_quota(monkeypatch):
    from src.domains.mgmt.routes import devbox as dv

    cid, cname = _mk_credential(owner="p14-owner", scope="user", platform="devbox")
    pid = _devbox_provider_with_relay(cid)
    try:
        extra = dv._credential_provider_extra(cid)
        assert extra["relay_key_id"] == "relay-k1"
        assert extra["relay_key_name"] == "relay-name-1"

        import src.domains.runtime.public as rt_public
        monkeypatch.setattr(rt_public, "active_sandbox_credential_ids",
                            lambda *_a, **_k: [cid])
        existing_cid, existing_key = dv._existing_auto_credential_info("p14-owner")
        assert existing_cid == cid and existing_key == "relay-name-1"

        monkeypatch.setattr(dv, "_owner_aks_for_cleanup", lambda *_a, **_k: ("ak", "sk"))
        monkeypatch.setattr(dv, "_relay_delete_key", lambda *_a, **_k: True)
        monkeypatch.setattr(dv, "_relay_base", lambda: "https://relay.test")
        out = dv.revoke_relay_key_for_credential(cid, "p14-owner")
        assert out["status"] == "ok"
        extra2 = dv._credential_provider_extra(cid)
        assert not (extra2.get("relay_key_id") or "").strip()
        assert extra2.get("relay_key_reclaimed_id") == "relay-k1"

        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_sandbox_provider_config SET extra_config=? WHERE id=?",
                      (json.dumps({"relay_key_id": "relay-k2",
                                   "relay_key_name": "n2"}), pid))
            db.commit()
        assert dv._mark_relay_key_reclaimed(credential_id=cid, key_id="relay-k2") is True
        assert not (dv._credential_provider_extra(cid).get("relay_key_id") or "").strip()

        _mk_template(pid)
        dv._purge_replaced_credential(cid)
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
            assert int(c.fetchone()[0] or 0) == 0, "mapping-only Provider 必须被清理"
    finally:
        _cleanup(provider_ids=(pid,), credential_ids=(cid,))


def test_scan_and_check_without_worker_return_200_queued_not_409(monkeypatch):
    import src.domains.mgmt.public as mgmt_public
    from src.domains.mgmt.admin import global_workers_support as gws
    from src.domains.mgmt.routes import settings as st

    cid, cname = _mk_credential(owner="p14-owner", scope="user")
    pid = _mk_provider(runtime_credential_id=0)
    _bind(pid, cid, "primary")
    tid = _mk_template(pid)
    user = {"id": 7, "username": "p14-owner", "token_type": "user"}

    def _no_worker(*_a, **_k):
        from fastapi import HTTPException
        _code = str(_k.get("error_code")
                    or (len(_a) > 1 and isinstance(_a[1], str) and _a[1])
                    or "NO_SCAN_EXECUTOR")
        raise HTTPException(status_code=409, detail={"code": 409,
                          "error_code": _code,
                          "error_group": "WORKER_OFFLINE"})

    monkeypatch.setattr(gws, "_require_worker_executor", _no_worker)
    monkeypatch.setattr(mgmt_public, "enqueue_sandbox_worker_job",
                        lambda *_a, **_k: "job-queued-1")
    try:
        scan = st.scan_sandbox_templates(pid, user=user)
        assert scan["status"] == "queued"
        assert scan["worker_job_id"] == "job-queued-1" and scan["job_id"] == "job-queued-1"
        assert scan["reason"] == "NO_SCAN_EXECUTOR"
        for key in ("scanned", "valid", "added", "disabled", "updated",
                    "added_templates", "existing_templates", "executor"):
            assert key in scan, key

        check = st.check_sandbox_template(tid, user=user)
        assert check["status"] == "queued"
        assert check["worker_job_id"] == "job-queued-1" and check["job_id"] == "job-queued-1"
        assert check["reason"] == "NO_TEMPLATE_CHECK_EXECUTOR"
        assert check["error"] == ""
    finally:
        _cleanup(provider_ids=(pid,), credential_ids=(cid,))



def _cleanup_revoke(provider_id: str = "", names=()):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        if provider_id:
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (provider_id,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (provider_id,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        for n in names:
            c.execute("SELECT id FROM runtime_credentials WHERE name=?", (n,))
            r = c.fetchone()
            if r:
                c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (r[0],))
                c.execute("DELETE FROM runtime_credentials WHERE id=?", (r[0],))
        db.commit()


def _patch_crypto(monkeypatch):
    from src.kernel import crypto, worker_package
    monkeypatch.setattr(worker_package, "ensure_package_ready", lambda: None)
    monkeypatch.setattr(crypto, "encrypt", lambda s: "enc:" + str(s or ""))
    monkeypatch.setattr(crypto, "decrypt", lambda s: str(s or "").removeprefix("enc:"))


def _create_worker(name: str):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody,
        admin_create_global_worker,
    )
    return admin_create_global_worker(
        GlobalWorkerBody(name=name, platform="cubesandbox", provider_mode="new",
                         endpoint="https://cube.example.test", api_key="test-key",
                         max_sandboxes=5, template_governance="review"),
        request=None, admin=ADMIN)


def _set_relay_archive(provider_id: str, key_id: str = "relay-key-1"):
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT extra_config FROM grape_t_sandbox_provider_config WHERE id=?",
                  (provider_id,))
        row = c.fetchone()
        extra = {}
        if row and row[0]:
            try:
                extra = json.loads(row[0])
            except (ValueError, TypeError):
                extra = {}
        if not isinstance(extra, dict):
            extra = {}
        extra.update({"relay_key_id": key_id, "relay_key_name": "grape-devbox-test"})
        c.execute("UPDATE grape_t_sandbox_provider_config SET extra_config=? WHERE id=?",
                  (json.dumps(extra, ensure_ascii=False), provider_id))
        db.commit()


def _provider_row(provider_id: str) -> tuple:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT runtime_credential_id, extra_config, validation_status, enabled "
                  "FROM grape_t_sandbox_provider_config WHERE id=?", (provider_id,))
        return c.fetchone()


def test_revoke_last_worker_clears_dangling_ref_and_reclaims_relay(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        admin_list_sandbox_inventory,
        admin_revoke_global_worker,
    )
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-revoke-last"
    _cleanup_revoke(names=(name,))
    pid = ""
    calls = []

    def _hook(credential_id, owner_name=""):
        calls.append((int(credential_id), str(owner_name or "")))
        return {"status": "ok", "key_name": "grape-devbox-test",
                "cleanup_url": "https://relay.example/keys"}

    monkeypatch.setattr(
        "src.domains.mgmt.routes.devbox.revoke_relay_key_for_credential", _hook)
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        cid = int(out["id"])
        _set_relay_archive(pid)

        res = admin_revoke_global_worker(cid, admin=ADMIN)

        assert calls and calls[0][0] == cid
        assert calls[0][1].startswith("admin:"), calls
        assert res["providers_detached"] == [pid]
        assert [x["provider_id"] for x in res["relay_key_cleanup"]] == [pid]

        row = _provider_row(pid)
        assert row is not None
        assert int(row[0] or 0) == 0, "最后一个 Worker 吊销后 runtime_credential_id 必须清零"
        extra = json.loads(row[1]) if row[1] else {}
        assert "relay_key_id" not in extra and "relay_key_name" not in extra
        assert row[2] == "pending"
        assert int(row[3] or 0) == 0

        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                      (pid,))
            assert int(c.fetchone()[0] or 0) == 0
            c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cid,))
            assert int(c.fetchone()[0] or 0) == 0

        data = admin_list_sandbox_inventory(admin=ADMIN)
        listed = [p for p in data["providers"] if p["provider_id"] == pid]
        assert listed, "吊销最后一个 Worker 后 Provider 不得从管理台列表消失"
        assert listed[0]["credential_ref_state"] in ("none", "")
        assert listed[0]["primary_credential_id"] == 0

        from src.domains.mgmt.admin.global_workers_routes import admin_delete_provider
        deleted = admin_delete_provider(pid, admin=ADMIN)
        assert deleted["deleted"] is True
        assert _provider_row(pid) is None
        pid = ""
    finally:
        _cleanup_revoke(provider_id=pid, names=(name,))


def test_revoke_then_attach_rebuilds_primary_relation(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        GlobalWorkerBody,
        admin_create_global_worker,
        admin_revoke_global_worker,
    )
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-reattach"
    _cleanup_revoke(names=(name, name + "-new"))
    pid = ""
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        admin_revoke_global_worker(int(out["id"]), admin=ADMIN)
        assert int(_provider_row(pid)[0] or 0) == 0

        new = admin_create_global_worker(
            GlobalWorkerBody(name=name + "-new", platform="cubesandbox",
                             provider_mode="attach", provider_id=pid, max_sandboxes=5),
            request=None, admin=ADMIN)
        assert new["provider_id"] == pid
        row = _provider_row(pid)
        assert int(row[0] or 0) == int(new["id"]), "重新接入必须重建 primary 引用"
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("SELECT role FROM grape_t_sandbox_provider_workers "
                      "WHERE provider_id=? AND credential_id=?", (pid, int(new["id"])))
            assert c.fetchone()[0] == "primary"
    finally:
        _cleanup_revoke(provider_id=pid, names=(name, name + "-new"))


def test_dangling_provider_stays_visible_and_user_api_hides_raw_id(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import (
        ProviderCreateBody,
        admin_create_provider,
        admin_delete_provider,
        admin_list_sandbox_inventory,
    )
    from src.domains.mgmt.routes import settings
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-dangling"
    pid = ""
    dangling = 987654321
    try:
        p = admin_create_provider(
            ProviderCreateBody(name=name, platform="cubesandbox",
                               endpoint="https://cube.example.test", api_key="test-key",
                               max_sandboxes=5),
            admin=ADMIN)
        pid = str(p["provider_id"])
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("UPDATE grape_t_sandbox_provider_config SET runtime_credential_id=? WHERE id=?",
                      (dangling, pid))
            db.commit()

        data = admin_list_sandbox_inventory(admin=ADMIN)
        listed = [p for p in data["providers"] if p["provider_id"] == pid]
        assert listed, "悬空 Provider 必须留在管理台列表里供管理员清理"
        assert listed[0]["credential_ref_state"] == "missing"

        monkeypatch.setattr(settings, "_sb_cred_brief_map", dict)
        out = settings.list_sandbox_providers(
            q=name, page=1, page_size=50,
            user={"id": 7, "username": "alice", "token_type": "user"})
        rows = [r for r in out["providers"] if r["id"] == pid]
        assert rows, "悬空 Provider 仍可在用户面列出，但不得暴露悬空凭据 id"
        assert rows[0]["runtime_credential_id"] == 0
        assert rows[0]["credential_ref_state"] == "missing"
        assert str(dangling) not in json.dumps(out)

        monkeypatch.setattr(
            "src.domains.mgmt.admin.global_workers_support._require_global_provider",
            lambda *_a, **_k: None)
        deleted = admin_delete_provider(pid, admin=ADMIN)
        assert deleted["deleted"] is True
        pid = ""
    finally:
        _cleanup_revoke(provider_id=pid)


def test_relay_reclaim_failure_is_audited_not_silent(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-relay-fail"
    _cleanup_revoke(names=(name,))
    pid = ""
    events = []

    def _hook(credential_id, owner_name=""):
        raise RuntimeError("relay API unreachable")

    def _audit(event, **kwargs):
        events.append((event, kwargs.get("detail") or {}))

    monkeypatch.setattr(
        "src.domains.mgmt.routes.devbox.revoke_relay_key_for_credential", _hook)
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit", _audit)
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        _set_relay_archive(pid)
        res = admin_revoke_global_worker(int(out["id"]), admin=ADMIN)
        assert res["relay_key_reclaim_failed"], "回收失败必须在响应里显式暴露"
        assert res["relay_key_cleanup"] == []
        assert any(str(detail.get("action") or "") == "revoke_relay_key_reclaim_failed"
                   for _event, detail in events), "回收失败必须写审计，不得静默"
        assert int(_provider_row(pid)[0] or 0) == 0
        pid = ""
    finally:
        _cleanup_revoke(provider_id=pid, names=(name,))


def _bindings(provider_id: str) -> tuple:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM grape_t_sandbox_provider_workers WHERE provider_id=?",
                  (provider_id,))
        mappings = int(c.fetchone()[0] or 0)
        c.execute("SELECT enabled, runtime_credential_id FROM grape_t_sandbox_provider_config "
                  "WHERE id=?", (provider_id,))
        row = c.fetchone()
    if not row:
        return mappings, -1, -1
    return mappings, int(row[0] or 0), int(row[1] or 0)


def _credential_exists(cred_id: int) -> bool:
    from src.kernel.session_manager import db, db_lock
    with db_lock:
        c = db.cursor()
        c.execute("SELECT COUNT(*) FROM runtime_credentials WHERE id=?", (cred_id,))
        return int(c.fetchone()[0] or 0) > 0


def _collect_audit(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr("src.domains.mgmt.auth.audit.log_audit",
                        lambda event, **kw: events.append((event, kw.get("detail") or {})))
    return events


def test_revoke_deletes_credential_before_detaching_mapping(monkeypatch):
    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-revoke-order"
    _cleanup_revoke(names=(name,))
    pid = ""
    seen = {}
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        cid = int(out["id"])
        real_delete = rc.delete_runtime_credential

        def _spy(cred_id):
            seen["at_delete"] = _bindings(pid)
            return real_delete(cred_id)

        monkeypatch.setattr(rc, "delete_runtime_credential", _spy)
        res = admin_revoke_global_worker(cid, admin=ADMIN)
        assert res["credential_deleted"] is True
        assert seen["at_delete"] == (1, 1, cid), "删除凭据时 mapping/Provider 必须还没动"
        assert _bindings(pid) == (0, 0, 0)
        assert not _credential_exists(cid)
    finally:
        _cleanup_revoke(provider_id=pid, names=(name,))


def test_revoke_credential_delete_failure_500_and_bindings_untouched(monkeypatch):
    from fastapi import HTTPException

    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-revoke-del-fail"
    _cleanup_revoke(names=(name,))
    pid = ""
    relay_calls: list = []
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        cid = int(out["id"])
        _set_relay_archive(pid)
        monkeypatch.setattr(
            "src.domains.mgmt.routes.devbox.revoke_relay_key_for_credential",
            lambda *a, **k: relay_calls.append(a) or {"status": "ok"})
        events = _collect_audit(monkeypatch)

        def _boom(_cred_id):
            raise RuntimeError("db connection lost")

        monkeypatch.setattr(rc, "delete_runtime_credential", _boom)
        with pytest.raises(HTTPException) as ei:
            admin_revoke_global_worker(cid, admin=ADMIN)
        assert ei.value.status_code == 500
        assert ei.value.detail["error_code"] == "CREDENTIAL_DELETE_FAILED"
        assert _credential_exists(cid)
        assert _bindings(pid) == (1, 1, cid)
        assert relay_calls == []
        assert any(d.get("action") == "revoke_credential_delete_failed"
                   and d.get("outcome") == "failed" for _e, d in events), \
            "删除失败必须独立审计"
        assert not any(e == "runtime_credential_revoked" for e, _d in events), \
            "删除失败不得写成功吊销审计"
    finally:
        _cleanup_revoke(provider_id=pid, names=(name,))


def test_revoke_compensation_is_reentrant_when_credential_already_gone(monkeypatch):
    from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-revoke-reentrant"
    _cleanup_revoke(names=(name,))
    pid = ""
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        cid = int(out["id"])
        from src.kernel.session_manager import db, db_lock
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
            db.commit()
        assert _bindings(pid) == (1, 1, cid), "前置：凭据没了但 mapping/引用还在"
        res = admin_revoke_global_worker(cid, admin=ADMIN)
        assert res["revoked"] is True
        assert res["credential_deleted"] is False
        assert res["providers_detached"] == [pid]
        assert _bindings(pid) == (0, 0, 0)
    finally:
        _cleanup_revoke(provider_id=pid, names=(name,))


def test_revoke_unknown_credential_still_404():
    from fastapi import HTTPException

    from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
    with pytest.raises(HTTPException) as ei:
        admin_revoke_global_worker(987654999, admin=ADMIN)
    assert ei.value.status_code == 404
    assert ei.value.detail["error_code"] == "CREDENTIAL_NOT_FOUND"


def test_revoke_delete_rowcount_zero_continues_compensation(monkeypatch):
    from src.domains.contracts import runtime_credentials_contract as rc
    from src.domains.mgmt.admin.global_workers_routes import admin_revoke_global_worker
    _patch_crypto(monkeypatch)
    name = "gw-test-p0-revoke-zero"
    _cleanup_revoke(names=(name,))
    pid = ""
    try:
        out = _create_worker(name)
        pid = str(out["provider_id"])
        cid = int(out["id"])
        events = _collect_audit(monkeypatch)
        monkeypatch.setattr(rc, "delete_runtime_credential", lambda _cred_id: 0)
        res = admin_revoke_global_worker(cid, admin=ADMIN)
        assert res["revoked"] is True
        assert res["credential_deleted"] is False
        assert res["providers_detached"] == [pid]
        assert _bindings(pid) == (0, 0, 0)
        assert any(e == "runtime_credential_revoked" and d.get("credential_deleted") is False
                   for e, d in events)
    finally:
        _cleanup_revoke(provider_id=pid, names=(name,))

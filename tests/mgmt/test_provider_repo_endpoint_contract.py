import json
import uuid
from datetime import datetime, timezone

from src.domains.mgmt import provider_credential_ref as repo
from src.domains.mgmt.admin import sandbox_providers as sp
from src.domains.mgmt.routes import settings as st

ADMIN = {"id": 9, "username": "console-admin", "token_type": "admin"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _mk_credential(owner="repo-owner", scope="user", platform="cubesandbox"):
    from src.kernel.session_manager import db, db_lock

    _name = f"repo-{uuid.uuid4().hex[:10]}"
    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO runtime_credentials "
            "(token_hash, name, cred_type, platform, status, scope, owner_name, "
            "credential_uid, last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"sha-{uuid.uuid4().hex}", _name, "sandbox", platform, "active",
             scope, owner, str(uuid.uuid4()), _now()))
        cid = int(c.lastrowid)
        db.commit()
    return cid, _name


def _mk_provider(pid, runtime_credential_id=0, platform="cubesandbox", name="repo-provider"):
    from src.kernel.session_manager import db, db_lock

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


def _bind(pid, cid, role="primary"):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        c.execute(
            "INSERT INTO grape_t_sandbox_provider_workers "
            "(provider_id, credential_id, role, created_by, created_at) VALUES (?,?,?,?,?)",
            (pid, int(cid), role, "tester", _now()))
        db.commit()


def _cleanup(provider_ids=(), credential_ids=()):
    from src.kernel.session_manager import db, db_lock

    with db_lock:
        c = db.cursor()
        for pid in provider_ids:
            c.execute("DELETE FROM grape_t_engine_template_binding WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_templates WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE provider_id=?", (pid,))
            c.execute("DELETE FROM grape_t_sandbox_provider_config WHERE id=?", (pid,))
        for cid in credential_ids:
            c.execute("DELETE FROM grape_t_sandbox_provider_workers WHERE credential_id=?", (cid,))
            c.execute("DELETE FROM runtime_credentials WHERE id=?", (cid,))
        db.commit()


def _provider_view(rows, pid):
    return next((r for r in rows if str(r.get("provider_id") or r.get("id")) == pid), None)


def test_mapping_only_provider_agrees_across_admin_and_settings():
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    _mk_provider(pid, runtime_credential_id=0)
    cid, cname = _mk_credential(owner="repo-owner", scope="global")
    _bind(pid, cid, "primary")
    user = {"id": 7, "username": "repo-owner", "token_type": "user"}
    try:
        assert repo.resolve_provider_credential_id(pid) == cid
        assert st._sb_provider_credential_id(pid) == cid

        inv = sp.admin_list_sandbox_inventory(admin=ADMIN)
        prow = _provider_view(inv["providers"], pid)
        assert prow is not None, pid
        assert prow["primary_credential_id"] == cid
        assert prow["credential_ref_state"] == "ok"
        worker = next(w for w in inv["workers"] if str(w.get("provider_id")) == pid)
        assert int(worker["credential_id"]) == cid
        assert worker["credential_ref_state"] == "ok"
        assert worker["orphan"] is False

        out = st.list_sandbox_providers(page=1, page_size=200, user=user)
        srow = _provider_view(out["providers"], pid)
        assert srow is not None, pid
        assert srow["credential_ref_state"] == "ok"
        assert srow["credential_name"] == cname
        assert srow["runtime_credential_id"] == 0
        assert srow["scope"] == "global"

        cfgs = st.list_provider_configs(user=ADMIN)["configs"]
        crow = _provider_view(cfgs, pid)
        assert crow is not None, pid
        assert crow["runtime_credential_id"] == cid
        assert crow["credential_ref_state"] == "ok"
        assert crow.get("provider_uid")

        assert st._provider_visible_to_user(pid, user) is True
        assert st._provider_config_owner_visible(pid, user) is True
        other = {"id": 8, "username": "someone-else", "token_type": "user"}
        assert st._provider_config_owner_visible(pid, other) is False
        assert st._provider_visible_to_user(pid, other) is True
    finally:
        _cleanup(provider_ids=(pid,), credential_ids=(cid,))


def test_dangling_provider_keeps_repair_bucket_and_hides_numeric_id():
    dangling = 987654321
    pid = f"prv-{uuid.uuid4().hex[:12]}"
    _mk_provider(pid, runtime_credential_id=0)
    _bind(pid, dangling, "primary")
    plain = {"id": 7, "username": "plain-user", "token_type": "user"}
    try:
        inv = sp.admin_list_sandbox_inventory(admin=ADMIN)
        prow = _provider_view(inv["providers"], pid)
        assert prow is not None, "悬空 Provider 从管理台消失"
        assert prow["credential_ref_state"] == "missing"
        worker = next(w for w in inv["workers"] if str(w.get("provider_id")) == pid)
        assert worker["credential_ref_state"] == "missing"
        assert worker["worker_state"] == "missing"
        assert worker["worker_available"] is False
        assert worker["orphan"] is True
        assert worker["name"] == ""

        out = st.list_sandbox_providers(page=1, page_size=200, user=plain)
        srow = _provider_view(out["providers"], pid)
        assert srow is not None, "悬空 Provider 从用户面消失（应由平台级过滤承接）"
        assert srow["credential_ref_state"] == "missing"
        assert srow["runtime_credential_id"] == 0
        assert str(dangling) not in json.dumps(out)

        cfgs = st.list_provider_configs(user=ADMIN)["configs"]
        crow = _provider_view(cfgs, pid)
        assert crow is not None, pid
        assert crow["credential_ref_state"] == "missing"

        assert repo.resolve_provider_credential_id(pid) == dangling
        from src.kernel.bulk_read import reader
        with reader() as c:
            assert repo.provider_ids_by_credential(c, dangling) == [pid]
            assert repo.provider_worker_count(c, pid) == 1
    finally:
        _cleanup(provider_ids=(pid,))


def test_settings_provider_list_paging_structure_unchanged():
    res = st.list_sandbox_providers(page=1, page_size=1,
                                    user={"id": 1, "username": "x", "token_type": "admin"})
    assert set(res) == {"providers", "total", "page", "page_size"}
    assert res["page"] == 1 and res["page_size"] == 1
    assert len(res["providers"]) <= 1
    assert isinstance(res["total"], int)

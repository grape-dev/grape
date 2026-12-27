import os

os.environ.setdefault("GRAPE_CREDENTIAL_KEYS", "dev:test")

import json
import uuid

import pytest

from src.kernel.session_manager import db, db_lock

_PROBE_ADMIN_ID = 990001


def _mk_probe_admin():
    with db_lock:
        db.execute(
            "INSERT OR REPLACE INTO admin_accounts (id, username, password_hash, token_version) "
            "VALUES (?,?,?,?)", (_PROBE_ADMIN_ID, "uc42_probe_admin", "x", 1))
        db.commit()


def _cleanup_probe_admin():
    with db_lock:
        db.execute("DELETE FROM admin_accounts WHERE id=?", (_PROBE_ADMIN_ID,))
        db.commit()



def test_uc42_1_registry_lookup_and_reject():
    from src.domains.mgmt.user.credential_registry import lookup
    from src.domains.mgmt.user import system_credentials as sc

    assert lookup("huawei_cloud") is not None
    assert lookup("gitcode_pat") is not None
    assert lookup("bot") is not None
    assert lookup("oauth_client") is not None
    assert lookup("nonexistent_key") is None
    assert lookup("") is None
    _mk_probe_admin()
    try:
        with pytest.raises(ValueError, match="unknown system credential type"):
            sc.create("bogus_type", "v", operator_id=_PROBE_ADMIN_ID)
    finally:
        _cleanup_probe_admin()


def test_uc42_1b_dynamic_pat_via_platform_card():
    from src.domains.mgmt.user.credential_registry import lookup, is_deprecated
    assert lookup("gitcode_pat") is not None
    from src.domains.mgmt.user.credential_registry import _is_dynamic_pat
    assert _is_dynamic_pat("gitcode_pat") is True
    assert _is_dynamic_pat("nonexistent_platform_pat") is False
    assert _is_dynamic_pat("huawei_cloud") is False
    assert is_deprecated("gitcode_oauth") is True
    assert is_deprecated("gitcode_pat") is False


def test_uc42_1c_sensitive_fields_and_storage_mode():
    from src.domains.mgmt.user.credential_registry import (
        sensitive_fields, storage_mode_of, lookup)
    assert sensitive_fields("oauth_client") == ("client_secret",)
    assert sensitive_fields("huawei_cloud") == ("ak", "sk")
    assert sensitive_fields("vlm_api_key") == ()
    assert sensitive_fields("nonexistent") == ()
    for key in ("gitcode_pat", "huawei_cloud", "oauth_client", "obs_aksk"):
        assert storage_mode_of(key) == "encrypted", key
    spec = lookup("gitcode_pat")
    assert spec.storage_mode == "encrypted"
    assert spec.fields[0] == ("token", True, True)
    assert ("expires_at", False, False) in spec.fields
    assert ("expires_source", False, False) in spec.fields



def test_uc42_2_pat_registry_equivalence():
    from src.domains.mgmt.user.credential_registry import validate_fields, lookup
    for p in ("gitcode", "github", "gitee"):
        spec = lookup(f"{p}_pat")
        assert spec is not None and spec.scope == "user"
        ok, missing = validate_fields(f"{p}_pat", {"token": "tok"})
        assert ok and not missing
        ok2, missing2 = validate_fields(f"{p}_pat", {})
        assert not ok2 and missing2 == ("token",)
        ok3, _ = validate_fields(f"{p}_pat", {"token": "t", "note": "x"})
        assert ok3



def test_uc42_5_scope_mutual_exclusion():
    from src.domains.mgmt.user.credential_registry import SPECS, lookup
    keys = [s.key for s in SPECS]
    assert len(keys) == len(set(keys)), f"registry duplicate keys: {keys}"
    from src.domains.mgmt.user import system_credentials as sc
    _mk_probe_admin()
    try:
        with pytest.raises(ValueError, match="belongs to scope"):
            sc.create("huawei_cloud", {"ak": "a", "sk": "b"}, operator_id=_PROBE_ADMIN_ID)
        with pytest.raises(ValueError, match="belongs to scope"):
            sc.create("bot", "x", operator_id=_PROBE_ADMIN_ID)
    finally:
        _cleanup_probe_admin()



@pytest.fixture()
def probe_admin():
    _mk_probe_admin()
    yield
    with db_lock:
        db.execute("DELETE FROM grape_t_system_credentials WHERE cred_type='test_probe'")
        db.execute("DELETE FROM audit_logs WHERE event_type LIKE 'system_credential%' "
                   "AND operator_id=?", (_PROBE_ADMIN_ID,))
        db.commit()
        _cleanup_probe_admin()


def test_uc42_6_crud_admin_gate_and_encrypt_at_rest(probe_admin):
    from src.domains.mgmt.user import system_credentials as sc
    with pytest.raises(PermissionError):
        sc.create("test_probe", "sec_val", operator_id=999999)
    with pytest.raises(PermissionError):
        sc.update("test_probe", "sec_val", operator_id=0)
    rid = sc.create("test_probe", "sec_val", operator_id=_PROBE_ADMIN_ID)
    with db_lock:
        raw = db.execute("SELECT value, created_at, updated_at FROM grape_t_system_credentials "
                         "WHERE id=?", (rid,)).fetchone()
    assert raw is not None
    assert raw[0] != "sec_val" and ":" in raw[0], f"库内非密文: {raw[0][:20]}"
    assert raw[1] and raw[2], "created_at/updated_at 未被门面赋值"
    dto = sc.get("test_probe")
    assert dto.value == "sec_val" and dto.id == rid


def test_uc42_6_create_update_semantics(probe_admin):
    from src.domains.mgmt.user import system_credentials as sc
    rid = sc.create("test_probe", "v1", operator_id=_PROBE_ADMIN_ID)
    with pytest.raises(ValueError, match="already exists"):
        sc.create("test_probe", "v2", operator_id=_PROBE_ADMIN_ID)
    with pytest.raises(ValueError, match="unknown system credential type"):
        sc.update("never_created_probe", "v", operator_id=_PROBE_ADMIN_ID)
    with pytest.raises(ValueError, match="not found"):
        sc.update("oauth_client", "v", operator_id=_PROBE_ADMIN_ID)
    with db_lock:
        created_at = db.execute("SELECT created_at FROM grape_t_system_credentials WHERE id=?",
                                (rid,)).fetchone()[0]
    sc.update("test_probe", "v2_rotated", operator_id=_PROBE_ADMIN_ID)
    dto = sc.get("test_probe")
    assert dto.value == "v2_rotated"
    assert dto.id == rid and dto.created_at == created_at


def test_uc42_6_use_audit_triple(probe_admin):
    import time
    from src.domains.mgmt.user import system_credentials as sc
    rid = sc.create("test_probe", "audited_val", operator_id=_PROBE_ADMIN_ID)
    sc.update("test_probe", "audited_val_v2", operator_id=_PROBE_ADMIN_ID)
    dto = sc.use("test_probe", actor_id=42, executor_context="uc42")
    assert dto.value == "audited_val_v2" and dto.id == rid
    with db_lock:
        evs = db.execute(
            "SELECT event_type, COUNT(*) FROM audit_logs "
            "WHERE event_type LIKE 'system_credential%' AND operator_id=? "
            "GROUP BY event_type", (_PROBE_ADMIN_ID,)).fetchall()
    ev_map = dict(evs)
    assert ev_map.get("system_credential_create") == 1
    assert ev_map.get("system_credential_update") == 1
    with db_lock:
        detail = db.execute(
            "SELECT detail FROM audit_logs WHERE event_type='system_credential_update' "
            "AND operator_id=? ORDER BY id DESC LIMIT 1", (_PROBE_ADMIN_ID,)).fetchone()[0]
    assert "audited_val_v2" not in detail, "审计 detail 泄露明文"
    deadline = time.time() + 5
    urows = []
    while time.time() < deadline:
        with db_lock:
            urows = db.execute(
                "SELECT credential_kind, operation, initiating_actor_id, executor_context "
                "FROM grape_t_credential_usage_log WHERE credential_kind='system_credentials' "
                "AND credential_id=?", (rid,)).fetchall()
        if urows:
            break
        time.sleep(0.1)
    assert urows, "usage_log 消费审计未落库（5s 内）"
    assert urows[0][0] == "system_credentials"
    assert urows[0][1] == "system_cred_use:test_probe"
    assert urows[0][2] == "42" and urows[0][3] == "uc42"


def test_uc42_6_resolve_fallback_and_delete(probe_admin):
    import os as _os
    from src.domains.mgmt.user import system_credentials as sc
    _os.environ["VLM_API_KEY"] = "env_val_uc42"
    try:
        assert sc.resolve("vlm_api_key", actor_id=42) == "env_val_uc42"
        rid = sc.create("vlm_api_key", "db_authoritative_val",
                        operator_id=_PROBE_ADMIN_ID)
        assert sc.resolve("vlm_api_key", actor_id=42) == "db_authoritative_val"
        assert sc.delete("vlm_api_key", operator_id=_PROBE_ADMIN_ID) is True
        assert sc.resolve("vlm_api_key", actor_id=42) == "env_val_uc42"
        assert sc.delete("vlm_api_key", operator_id=_PROBE_ADMIN_ID) is False
    finally:
        _os.environ.pop("VLM_API_KEY", None)
        with db_lock:
            db.execute("DELETE FROM grape_t_system_credentials WHERE cred_type='vlm_api_key'")
            db.commit()


def test_uc42_6_fields_validation():
    from src.domains.mgmt.user import system_credentials as sc
    _mk_probe_admin()
    try:
        with pytest.raises(ValueError, match="missing required fields"):
            sc.create("obs_aksk", {"ak": "only_ak"}, operator_id=_PROBE_ADMIN_ID)
        rid = sc.create("obs_aksk", {"ak": "ak1", "sk": "sk1"},
                        operator_id=_PROBE_ADMIN_ID)
        dto = sc.get("obs_aksk")
        assert dto.value == {"ak": "ak1", "sk": "sk1"}
        rid2 = sc.create("test_probe", "plain_str_val", operator_id=_PROBE_ADMIN_ID)
        assert sc.get("test_probe").value == "plain_str_val"
    finally:
        with db_lock:
            db.execute("DELETE FROM grape_t_system_credentials WHERE cred_type IN "
                       "('obs_aksk','test_probe')")
            db.commit()
            _cleanup_probe_admin()


def test_uc42_6_unique_constraint_scope_id_empty():
    from src.domains.mgmt.user import system_credentials as sc
    _mk_probe_admin()
    try:
        rid = sc.create("test_probe", "v1", operator_id=_PROBE_ADMIN_ID)
        with db_lock:
            row = db.execute("SELECT scope_type, scope_id FROM grape_t_system_credentials "
                             "WHERE id=?", (rid,)).fetchone()
        assert row == ("system", ""), "scope 形态偏离（应为 system/''）"
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError):
            with db_lock:
                db.execute(
                    "INSERT INTO grape_t_system_credentials (id, scope_type, scope_id, "
                    "cred_type, value, created_at, updated_at) "
                    "VALUES (?, 'system', '', 'test_probe', 'x', 't', 't')",
                    (str(uuid.uuid4()),))
                db.commit()
    finally:
        with db_lock:
            db.execute("DELETE FROM grape_t_system_credentials WHERE cred_type='test_probe'")
            db.commit()
            _cleanup_probe_admin()

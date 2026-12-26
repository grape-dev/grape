import os
import sqlite3

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _restore_global_db_state():
    import importlib
    saved = {k: os.environ.get(k) for k in ("DEVOPS_DB_PATH",)}
    yield
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    for mod_name in ("src.domains.mgmt.user.db", "src.domains.mgmt.auth.grape_account_db", "src.domains.mgmt.admin.db",
                     "src.domains.mgmt.user.org_db", "src.kernel.persistence.repositories",
                     "src.kernel.persistence.credential_usage_log", "src.api.deps"):
        try:
            importlib.reload(importlib.import_module(mod_name))
        except Exception:
            pass


@pytest.fixture()
def fresh_db(tmp_path):
    import importlib
    dbp = str(tmp_path / "lifecycle.db")
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    for mod_name in ("src.domains.mgmt.user.db", "src.domains.mgmt.auth.grape_account_db", "src.domains.mgmt.admin.db",
                     "src.domains.mgmt.user.org_db", "src.kernel.persistence.repositories",
                     "src.kernel.persistence.credential_usage_log", "src.api.deps"):
        try:
            importlib.reload(importlib.import_module(mod_name))
        except Exception:
            pass
    db_setup.init_database()
    return dbp


def _is_uuid36(v) -> bool:
    return (isinstance(v, str) and len(v) == 36 and v.count("-") == 4
            and "-" not in v.replace("-", ""))


def test_new_user_uuid7_full_lifecycle(fresh_db):
    from src.domains.mgmt.auth import grape_account_db as gdb

    acct = gdb.create_grape_account("uc61_user", "uc61@example.com", "pw-uc61")
    assert acct, "create_grape_account 返回 None（注册路径异常）"
    uid = acct["id"]
    assert _is_uuid36(uid), f"新账号 id 应为 uuid36: {uid!r}"
    assert gdb.get_grape_account_by_id(uid)["username"] == "uc61_user"

    ticket = gdb.save_binding_ticket(
        uid, "gitee", "ext-uc61", external_login="uc61@gitee",
        external_name="uc61", original_user_id=uid)
    assert ticket, "save_binding_ticket 失败"
    info = gdb.validate_binding_ticket(ticket, uid, consume=False)
    assert info is not None, "validate_binding_ticket(consume=False) 判 mismatch=410 根因复发"
    assert info["provider"] == "gitee" and info["external_id"] == "ext-uc61"
    assert gdb.validate_binding_ticket(ticket, uid, consume=False) is not None
    info2 = gdb.validate_binding_ticket(ticket, uid, consume=True)
    assert info2 is not None, "validate_binding_ticket(consume=True) 误判 mismatch"
    assert not gdb.consume_binding_ticket(ticket), "票据应已随 validate 消费"
    assert gdb.validate_binding_ticket(ticket, uid) is None, "已消费票据重放必须拒（410 语义保留）"

    other = gdb.create_grape_account("uc61_other", "uc61o@example.com", "pw-x")
    t2 = gdb.save_binding_ticket(other["id"], "github", "ext-o")
    assert gdb.validate_binding_ticket(t2, uid, consume=False) is None, "跨用户票据必须拒"
    assert gdb.validate_binding_ticket(t2, other["id"], consume=False) is not None

    assert gdb.create_external_identity(uid, "gitee", "ext-uc61",
                                        external_login="uc61@gitee")
    idents = gdb.get_user_identities(uid)
    assert any(i["provider"] == "gitee" for i in idents)

    from src.kernel.persistence.credential_usage_log import log_usage
    row_id = log_usage("cred-uc61", uid, initiating_actor_id=uid,
                       operation="test", repo_key="o/r", flush=True)
    assert _is_uuid36(row_id), f"审计行 id 应为 uuid36: {row_id!r}"

    assert gdb.save_binding_ticket(uid, "gitcode", "ext-final",
                                   original_user_id=uid)
    con = sqlite3.connect(fresh_db)
    for table, col in (("binding_tickets", "initiating_user_id"),
                       ("binding_tickets", "original_user_id"),
                       ("external_identities", "grape_user_id"),
                       ("grape_t_credential_usage_log", "user_id"),
                       ("grape_t_credential_usage_log", "initiating_actor_id")):
        types = [r[0] for r in con.execute(
            f"SELECT DISTINCT typeof({col}) FROM {table} WHERE {col}=?",
            (uid,))]
        assert types == ["text"], f"{table}.{col} 存出混型: {types}"
    con.close()


def test_new_user_no_410_after_mixed_legacy_rows(fresh_db):
    from src.domains.mgmt.auth import grape_account_db as gdb
    con = sqlite3.connect(fresh_db)
    con.execute(
        "INSERT INTO grape_accounts(id, username, password_hash, status) "
        "VALUES ('24', 'legacy24', 'x', 1)")
    con.commit()
    con.close()
    new = gdb.create_grape_account("uc61b", "uc61b@example.com", "pw")
    assert _is_uuid36(new["id"])
    t_old = gdb.save_binding_ticket("24", "gitee", "e1")
    t_new = gdb.save_binding_ticket(new["id"], "gitee", "e2")
    assert gdb.validate_binding_ticket(t_old, "24", consume=False) is not None
    assert gdb.validate_binding_ticket(t_new, new["id"], consume=False) is not None
    assert gdb.validate_binding_ticket(t_old, new["id"], consume=False) is None, "存量/新用户票据不得互认"
    assert gdb.validate_binding_ticket(t_new, "24", consume=False) is None
    assert gdb.validate_binding_ticket(t_old, "24") is not None
    assert gdb.validate_binding_ticket(t_new, new["id"]) is not None



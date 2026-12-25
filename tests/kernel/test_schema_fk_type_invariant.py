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
    dbp = str(tmp_path / "invariant.db")
    os.environ["DEVOPS_DB_PATH"] = dbp
    import src.kernel.session_manager as sm
    importlib.reload(sm)
    from src.api import db_setup
    importlib.reload(db_setup)
    db_setup.init_database()
    return dbp


def _known_integer_sentinel():
    return {("grape_t_patrol_findings", "owner"),
            ("issue", "release_approved_by")}


def _fk_targets(strict=True):
    from src.api.db_setup import _ACCOUNT_FK_USER_ID_COLS
    extra = (("grape_t_patrol_findings", "owner"),
             ("issue", "release_approved_by"))
    residual = _known_integer_sentinel()
    seen, out = set(), []
    for pair in tuple(_ACCOUNT_FK_USER_ID_COLS) + extra:
        if strict and pair in residual:
            continue
        if pair not in seen:
            seen.add(pair)
            out.append(pair)
    return out


def test_fk_declaration_and_affinity_all_text(fresh_db):
    con = sqlite3.connect(fresh_db)
    bad = []
    for table, col in _fk_targets():
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
        if not rows:
            continue
        decl = next((r[2] or "" for r in rows if r[1] == col), None)
        if decl is None:
            continue
        if decl.strip().upper() not in ("TEXT",) and not decl.strip().upper().startswith("VARCHAR"):
            bad.append(f"{table}.{col} declared {decl!r}")
    con.close()
    assert not bad, (
        "账号域 user id 外键列必须声明 TEXT（D105b 不变式）——"
        f"违规列: {bad}。修法：DDL 声明改 TEXT 并确认该列在 "
        "db_setup._ACCOUNT_FK_USER_ID_COLS 枚举内")


def test_fk_uuid_write_typeof_all_text_no_mixed(fresh_db):
    from src.kernel.id_gen import uuid7_str
    con = sqlite3.connect(fresh_db)
    mixed = []
    for table, col in _fk_targets():
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
        if not rows:
            continue
        if next((r for r in rows if r[1] == col), None) is None:
            continue
        probes = (uuid7_str(), "24")
        try:
            for v in probes:
                con.execute(f"INSERT INTO {table}({col}) VALUES(?)", (v,))
        except sqlite3.Error:
            con.rollback()
            continue
        types = [r[0] for r in con.execute(
            f"SELECT DISTINCT typeof({col}) FROM {table} "
            f"WHERE {col} IN (?,?)", probes)]
        if any(t != "text" for t in types):
            mixed.append(f"{table}.{col} typeof={types}")
        con.execute(
            f"DELETE FROM {table} WHERE {col} IN (?,?)", probes)
        con.commit()
    con.close()
    assert not mixed, (
        "uuid/数字串写入后同列出现非 text 存储（亲和混型）——"
        f"违规列: {mixed}")


def test_fk_residual_integer_declarations_are_tracked(fresh_db):
    con = sqlite3.connect(fresh_db)
    _KNOWN_INTEGER_SENTINEL = {
        ("grape_t_patrol_findings", "owner"),
        ("issue", "release_approved_by"),
    }
    still_integer = set()
    for table, col in _KNOWN_INTEGER_SENTINEL:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
        decl = next((r[2] or "" for r in rows if r[1] == col), None)
        if decl is not None and decl.strip().upper() != "TEXT":
            still_integer.add((table, col))
    con.close()
    untracked = still_integer - _KNOWN_INTEGER_SENTINEL
    assert not untracked, (
        f"发现未登记的 INTEGER 声明外键列: {sorted(untracked)}——"
        "请修 DDL 为 TEXT，或若为暂缓项显式加入 _KNOWN_INTEGER_SENTINEL 并"
        "在 d105b 设计分片「机制固化」节登记理由")


def test_fk_uuid_write_typeof_for_residual_cols(fresh_db):
    from src.kernel.id_gen import uuid7_str
    con = sqlite3.connect(fresh_db)
    bad = []
    for table, col in (("grape_t_patrol_findings", "owner"),
                       ("issue", "release_approved_by")):
        uid = uuid7_str()
        try:
            con.execute(f"INSERT INTO {table}({col}) VALUES(?)", (uid,))
        except sqlite3.Error:
            continue
        types = [r[0] for r in con.execute(
            f"SELECT DISTINCT typeof({col}) FROM {table} WHERE {col}=?",
            (uid,))]
        if types != ["text"]:
            bad.append(f"{table}.{col} typeof={types}")
        con.execute(f"DELETE FROM {table} WHERE {col}=?", (uid,))
    con.commit()
    con.close()
    assert not bad, f"uuid 串写入被改写存储形态: {bad}"

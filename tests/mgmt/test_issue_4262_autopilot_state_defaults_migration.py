import sqlite3

import pytest

from src.domains.mgmt.migrations import autopilot_dispatch_state as mig

MIG_VERSION = "202611250007"
MIG_NAME = "autopilot-state-column-defaults"
COLS = tuple(col for col, _ddl in mig.STATE_COLUMNS)
DDL_BY_COL = dict(mig.STATE_COLUMNS)


class _ModifyRecorder:

    def __init__(self, accepted: bool = True):
        self.accepted = accepted
        self.ddls = []

    def __call__(self, cursor, ddl, *, kind_hint=""):
        self.ddls.append((ddl, kind_hint))
        return self.accepted


@pytest.fixture
def mysql_info(monkeypatch):

    def _setup(states: dict, *, accepted: bool = True) -> _ModifyRecorder:
        _patch_mysql_backend(monkeypatch, True)
        monkeypatch.setattr(mig, "_state_column_defaults", lambda _conn: dict(states),
                           raising=False)
        rec = _ModifyRecorder(accepted)
        monkeypatch.setattr(_db_setup(), "_destructive_ddl", rec, raising=False)
        return rec

    return _setup


def _conn():
    return sqlite3.connect(":memory:")


def _module(name: str):
    import importlib

    return importlib.import_module(name)


def _patch_mysql_backend(monkeypatch, value: bool) -> None:
    monkeypatch.setattr(_module("src.kernel.session_manager"),
                        "_is_mysql_backend", lambda: value)


def _db_setup():
    return _module("src.api.db_setup")




def test_classify_column_default_is_three_state():
    assert mig.classify_column_default({}, "dispatch_state") == mig.DEFAULT_MISSING
    assert mig.classify_column_default(
        {"dispatch_state": None}, "dispatch_state") == mig.DEFAULT_NULL
    assert mig.classify_column_default(
        {"dispatch_state": ""}, "dispatch_state") == mig.DEFAULT_OK
    assert mig.classify_column_default(
        {"dispatch_state": "_utf8mb4''"}, "dispatch_state") == mig.DEFAULT_OTHER
    assert mig.DEFAULT_NULL != mig.DEFAULT_OK
    assert mig.DEFAULT_MISSING != mig.DEFAULT_OK




def test_ensure_is_zero_write_when_defaults_are_empty_string(mysql_info):
    rec = mysql_info({col: "" for col in COLS})
    assert mig.ensure_state_column_defaults(_conn()) == 0
    assert rec.ddls == [], "已收敛为空串不得再发 MODIFY（幂等）"


def test_post_check_passes_when_defaults_are_empty_string(mysql_info):
    mysql_info({col: "" for col in COLS})
    mig.state_column_defaults_converged(_conn())




def test_ensure_modifies_every_column_without_default(mysql_info):
    rec = mysql_info({col: None for col in COLS})
    fixed = mig.ensure_state_column_defaults(_conn())

    assert fixed == 3, "COLUMN_DEFAULT IS NULL 是待修态，三列都要 MODIFY"
    assert [ddl for ddl, _kind in rec.ddls] == [
        f"ALTER TABLE {mig.TABLE} MODIFY COLUMN {col} {DDL_BY_COL[col]}" for col in COLS]
    assert {kind for _ddl, kind in rec.ddls} == {"cleanup"}, "危险 DDL 必须走 cleanup 语义"


def test_post_check_fails_for_null_default(mysql_info):
    mysql_info({col: None for col in COLS})
    with pytest.raises(RuntimeError) as ei:
        mig.state_column_defaults_converged(_conn())
    assert "dispatch_state" in str(ei.value)
    assert "not stamped" in str(ei.value), "post_check 不收敛必须拦住盖章"




def test_ensure_raises_and_writes_nothing_when_column_missing(mysql_info):
    rec = mysql_info({col: "" for col in COLS if col != "dispatch_state_at"})
    with pytest.raises(RuntimeError) as ei:
        mig.ensure_state_column_defaults(_conn())

    message = str(ei.value)
    assert "missing" in message and "dispatch_state_at" in message
    assert "202611240007" in message, "缺列只能由补列迁移修，需在报错里指明来源"
    assert rec.ddls == [], "缺列时不得对现存列半途改定义（会留下未收敛的半态）"


def test_post_check_fails_for_missing_column(mysql_info):
    mysql_info({col: "" for col in COLS if col != "dispatch_state_at"})
    with pytest.raises(RuntimeError) as ei:
        mig.state_column_defaults_converged(_conn())
    assert "missing" in str(ei.value)
    assert "dispatch_state_at" in str(ei.value)




def test_ensure_repairs_expression_default(mysql_info):
    rec = mysql_info({col: "_utf8mb4''" for col in COLS})
    assert mig.ensure_state_column_defaults(_conn()) == 3
    assert len(rec.ddls) == 3


def test_post_check_fails_for_expression_default(mysql_info):
    mysql_info({col: "_utf8mb4''" for col in COLS})
    with pytest.raises(RuntimeError):
        mig.state_column_defaults_converged(_conn())


def test_ensure_only_repairs_unconverged_columns(mysql_info):
    rec = mysql_info({"dispatch_state": None, "dispatch_state_reason": "",
                      "dispatch_state_at": ""})
    fixed = mig.ensure_state_column_defaults(_conn())

    assert fixed == 1, "混合态只修 NULL 那一列（把 NULL 当已修就是假绿）"
    assert [ddl for ddl, _kind in rec.ddls] == [
        f"ALTER TABLE {mig.TABLE} MODIFY COLUMN dispatch_state {DDL_BY_COL['dispatch_state']}"]




def test_ensure_raises_when_cleanup_gate_blocks(mysql_info):
    mysql_info({col: None for col in COLS}, accepted=False)
    with pytest.raises(RuntimeError) as ei:
        mig.ensure_state_column_defaults(_conn())
    assert "cleanup gate" in str(ei.value)


def test_sqlite_backend_is_noop(monkeypatch):
    _patch_mysql_backend(monkeypatch, False)
    assert mig.ensure_state_column_defaults(_conn()) == 0
    mig.state_column_defaults_converged(_conn())


def test_migration_registered_as_mgmt_cleanup_with_post_check():
    ds = _db_setup()

    mers = [m for m in ds._MIGRATIONS if m.version == MIG_VERSION]
    assert len(mers) == 1, f"{MIG_VERSION} 应唯一注册，实际 {[m.name for m in mers]}"
    mer = mers[0]
    assert mer.name == MIG_NAME
    assert mer.kind == "cleanup", "MODIFY COLUMN 属危险 DDL，必须 cleanup + 门槛"
    assert tuple(mer.domains) == ("mgmt",), "autopilot_tasks 归 mgmt 域"
    assert callable(mer.fn)
    assert callable(mer.post_check), "默认值可判定，必须带 post_check（Issue #3648）"




def _conn_with_rows(rows) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        f"CREATE TABLE {mig.TABLE} (id INTEGER PRIMARY KEY, dispatch_state TEXT, "
        "dispatch_state_reason TEXT, dispatch_state_at TEXT)")
    for reason in rows:
        conn.execute(
            f"INSERT INTO {mig.TABLE} (dispatch_state_reason) VALUES (?)", (reason,))
    conn.commit()
    return conn


def test_ensure_reports_overlong_values_before_any_ddl(mysql_info):
    rec = mysql_info({col: None for col in COLS})
    conn = _conn_with_rows(["x" * 400, "ok"])
    with pytest.raises(RuntimeError) as ei:
        mig.ensure_state_column_defaults(conn)

    message = str(ei.value)
    assert "dispatch_state_reason" in message
    assert "400" in message and "1 行" in message
    assert "1406" in message, "报错要写明 strict 下的真实失败码（运维才能定位）"
    assert rec.ddls == [], "超长预检必须早于第一列 MODIFY（不留改了一半的半态）"


def test_ensure_proceeds_when_length_probe_unmeasurable(mysql_info):
    rec = mysql_info({col: None for col in COLS})
    assert mig.ensure_state_column_defaults(_conn()) == 3
    assert len(rec.ddls) == 3


def test_length_probe_falls_back_to_sqlite_length(mysql_info):
    mysql_info({col: None for col in COLS})
    conn = _conn_with_rows(["y" * 300])
    rows, longest = mig._overlong_state_values(conn, "dispatch_state_reason")
    assert (rows, longest) == (1, 300)




def test_verify_migration_targets_exposes_state_default_drift(monkeypatch, tmp_path):
    ds = _db_setup()
    monkeypatch.setattr(_module("src.domains.mgmt.migrations.category_collapse_dict"),
                        "verify_category_collapse", lambda conn=None: None)
    monkeypatch.setattr(_module("src.domains.mgmt.migrations.org_repo_create_options"),
                        "verify_org_repo_create_columns", lambda conn=None: None)

    def _drift(conn=None):
        raise RuntimeError("DEFAULT not normalized for [('dispatch_state', None)]")

    monkeypatch.setattr(mig, "state_column_defaults_converged", _drift)
    conn = sqlite3.connect(str(tmp_path / "mgmt.db"))
    failures = ds.verify_migration_targets(conn=conn, domain="mgmt")
    assert any("autopilot" in f and "dispatch_state" in f for f in failures), failures
    with pytest.raises(RuntimeError):
        ds.verify_migration_targets(conn=conn, domain="mgmt", raise_on_fail=True)
    conn.close()


def test_verify_migration_targets_calls_converged_check(monkeypatch, tmp_path):
    ds = _db_setup()
    monkeypatch.setattr(_module("src.domains.mgmt.migrations.category_collapse_dict"),
                        "verify_category_collapse", lambda conn=None: None)
    monkeypatch.setattr(_module("src.domains.mgmt.migrations.org_repo_create_options"),
                        "verify_org_repo_create_columns", lambda conn=None: None)
    calls = []
    monkeypatch.setattr(mig, "state_column_defaults_converged",
                        lambda conn=None: calls.append(conn))
    conn = sqlite3.connect(str(tmp_path / "mgmt2.db"))
    assert ds.verify_migration_targets(conn=conn, domain="mgmt") == []
    assert calls == [conn], "mgmt 分支必须调用状态列默认值核对（否则旧盖章库漂移无人发现）"
    conn.close()

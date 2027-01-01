"""钉住 #67 知识迁移的一段回归：

`_migrate_knowledge_dedup_and_ref` 为了给 `scene_knowledge_ref` 补一个
`updated_by` 列，原来是「DROP TABLE + CREATE TABLE」整表重建，而且这段放在函数
末尾 —— 跟在 `INSERT IGNORE` 回填之后。

两个后果：
1. 回填刚写进去的 scene→knowledge 绑定被整体抹掉，之后全仓再没有一处往这张表
   INSERT，表从此为空（MySQL 老库升级即触发）。
2. `autocommit=True`，DROP 立刻提交；CREATE 一旦失败（外键缺表、行格式不兼容、
   权限不足），表永久消失，错误只写一行 `log.warning`。

现在改成 `ALTER TABLE ... ADD COLUMN`，并挪到函数最前面；补列失败则整段跳过、
记 ERROR、写进 `_LEGACY_BLOCKED_DDL` 阻止 legacy 章，下次启动重试。
"""
import ast
import sys
import threading
from pathlib import Path

import pytest

SRC_PATH = Path(__file__).resolve().parents[2] / "src" / "api" / "db_setup.py"
SRC_TEXT = SRC_PATH.read_text(encoding="utf-8")
FUNC = "_migrate_knowledge_dedup_and_ref"
HELPER = "_ensure_scene_knowledge_ref_updated_by_mysql"

CFG = {"host": "h", "port": 3306, "user": "u", "password": "p", "database": "d"}


# ---------------------------------------------------------------- 假 pymysql


class _Sink:
    def __init__(self):
        self.sql = []
        self.conns = []


class _FakeCursor:
    def __init__(self, sink, has_col, fail_on):
        self.sink = sink
        self.has_col = has_col
        self.fail_on = fail_on
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        for frag in self.fail_on:
            if frag in sql:
                raise RuntimeError(f"fake 拒绝执行: {frag}")
        flat = " ".join(sql.split())
        self.sink.sql.append(flat)
        if flat.upper().startswith("SELECT COUNT(*)"):
            self._row = (self.has_col,)

    def fetchone(self):
        return self._row if self._row is not None else (0,)


class _FakeConn:
    def __init__(self, sink, has_col, fail_on):
        self.sink = sink
        self.has_col = has_col
        self.fail_on = fail_on
        self.closed = False

    def cursor(self):
        return _FakeCursor(self.sink, self.has_col, self.fail_on)

    def close(self):
        self.closed = True


def _install_pymysql(monkeypatch, *, has_col: bool, fail_on=()):
    sink = _Sink()

    def _connect(**_kw):
        conn = _FakeConn(sink, has_col, fail_on)
        sink.conns.append(conn)
        return conn

    fake = type("FakePymysql", (), {"connect": staticmethod(_connect)})
    monkeypatch.setitem(sys.modules, "pymysql", fake)

    import src.kernel.mysql_compat as mc
    monkeypatch.setattr(mc, "mysql_config", lambda: dict(CFG))
    return sink


# ---------------------------------------------------------------- 补列行为


def test_adds_column_with_alter_when_missing(monkeypatch):
    from src.api import db_setup as ds

    sink = _install_pymysql(monkeypatch, has_col=False)
    assert ds._ensure_scene_knowledge_ref_updated_by_mysql() is True

    flat = "\n".join(sink.sql)
    assert "ALTER TABLE scene_knowledge_ref ADD COLUMN updated_by" in flat, (
        "补列没有走 ALTER —— 加一列不需要、也不该整表重建")
    assert "DROP TABLE" not in flat.upper(), (
        "为了加一列 DROP 整表：存量绑定会被抹掉，且 CREATE 失败就永久缺表")


def test_no_ddl_when_column_already_present(monkeypatch):
    from src.api import db_setup as ds

    sink = _install_pymysql(monkeypatch, has_col=True)
    assert ds._ensure_scene_knowledge_ref_updated_by_mysql() is True
    assert not any(s.upper().startswith("ALTER") for s in sink.sql)
    assert not any("DROP" in s.upper() for s in sink.sql)


def test_alter_failure_returns_false_and_logs_error(monkeypatch, caplog):
    from src.api import db_setup as ds

    _install_pymysql(monkeypatch, has_col=False, fail_on=("ADD COLUMN",))
    with caplog.at_level("ERROR"):
        assert ds._ensure_scene_knowledge_ref_updated_by_mysql() is False
    assert any(r.levelname == "ERROR" and "updated_by" in r.getMessage()
               for r in caplog.records), "补列失败必须 ERROR —— 以前只是 warning"


def test_connect_failure_returns_false_and_logs_error(monkeypatch, caplog):
    from src.api import db_setup as ds
    import src.kernel.mysql_compat as mc

    def _boom(**_kw):
        raise RuntimeError("can't reach mysql")

    monkeypatch.setitem(sys.modules, "pymysql",
                        type("FakePymysql", (), {"connect": staticmethod(_boom)}))
    monkeypatch.setattr(mc, "mysql_config", lambda: dict(CFG))

    with caplog.at_level("ERROR"):
        assert ds._ensure_scene_knowledge_ref_updated_by_mysql() is False
    assert any(r.levelname == "ERROR" for r in caplog.records)


# ---------------------------------------------------------------- 结构约束


def _func_node(name=FUNC):
    tree = ast.parse(SRC_TEXT)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"找不到函数 {name}")


def test_add_column_runs_before_repopulate():
    node = _func_node()

    call_lines, insert_lines = [], []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        fn = sub.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
        if name == HELPER:
            call_lines.append(sub.lineno)
        if name in ("execute", "executemany") and sub.args:
            seg = ast.get_source_segment(SRC_TEXT, sub.args[0]) or ""
            if "INSERT_IGNORE_SCENE_KNOWLEDGE_REF" in seg:
                insert_lines.append(sub.lineno)

    assert call_lines, f"{FUNC} 没有再调用 {HELPER}"
    assert insert_lines, "没找到回填语句，用例前提失效"
    first_call, first_insert = min(call_lines), min(insert_lines)
    assert first_call < first_insert, (
        f"补列（L{first_call}）必须排在回填（L{first_insert}）之前 —— "
        f"补列放在后面时，重建会把回填结果整体抹掉")


def test_function_never_drops_scene_knowledge_ref():
    node = _func_node()
    body = " ".join((ast.get_source_segment(SRC_TEXT, node) or "").split())
    assert "DROP TABLE IF EXISTS scene_knowledge_ref" not in body, (
        "该函数又在 DROP scene_knowledge_ref：这张表存的是场景↔知识绑定，"
        "重建等于清空，加列请用 ALTER")


def test_failure_skips_repopulate_and_blocks_legacy_stamp(monkeypatch):
    """补列失败时整段跳过，并写进 _LEGACY_BLOCKED_DDL，避免盖章后永不重试。"""
    from src.api import db_setup as ds
    import src.kernel.mysql_compat as mc

    monkeypatch.setattr(mc, "get_db_backend", lambda: "mysql")
    monkeypatch.setattr(ds, HELPER, lambda: False)

    class _Boom:
        def __enter__(self):
            raise AssertionError("补列失败后不该再进 db_lock 继续回填")

        def __exit__(self, *a):
            return False

    old_lock, old_blocked = ds.db_lock, list(ds._LEGACY_BLOCKED_DDL)
    ds.db_lock = _Boom()
    ds._LEGACY_BLOCKED_DDL.clear()
    try:
        ds._migrate_knowledge_dedup_and_ref()
        assert ds._LEGACY_BLOCKED_DDL, (
            "补列失败却没留痕：legacy-stamp 会照盖，下次启动不再重试")
    finally:
        ds.db_lock = old_lock
        ds._LEGACY_BLOCKED_DDL[:] = old_blocked


def test_sqlite_path_skips_mysql_helper(monkeypatch):
    """sqlite 分支不进 MySQL 补列逻辑（生产默认后端就是 sqlite）。"""
    from src.api import db_setup as ds
    import src.kernel.mysql_compat as mc

    monkeypatch.setattr(mc, "get_db_backend", lambda: "sqlite")
    calls = {"n": 0}

    def _spy():
        calls["n"] += 1
        return True

    monkeypatch.setattr(ds, HELPER, _spy)

    class _Stop(Exception):
        pass

    class _BoomDb:
        def cursor(self):
            raise _Stop()

    old_db, old_lock = ds.db, ds.db_lock
    ds.db, ds.db_lock = _BoomDb(), threading.RLock()
    try:
        with pytest.raises(_Stop):
            ds._migrate_knowledge_dedup_and_ref()
    finally:
        ds.db, ds.db_lock = old_db, old_lock

    assert calls["n"] == 0, "sqlite 上不该走 MySQL 补列"

import ast
import pathlib
import sqlite3

import pytest

from src.api import db_setup as D

REPO = pathlib.Path(__file__).resolve().parents[2]


class _Cur:

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql):
        return self._conn.cursor().execute(sql)


def test_raise_on_guard_raises_when_owner_guard_skips(monkeypatch):
    monkeypatch.setattr(D, "_owned_skip", lambda *a, **k: True)
    with pytest.raises(RuntimeError) as ei:
        D._ensure_column(_Cur(sqlite3.connect(":memory:")), "scene_market",
                         "cat_l1_id", "INTEGER DEFAULT 0", raise_on_guard=True)
    assert "域归属守卫跳过" in str(ei.value)


def test_default_keeps_legacy_silent_skip(monkeypatch):
    monkeypatch.setattr(D, "_owned_skip", lambda *a, **k: True)
    assert D._ensure_column(_Cur(sqlite3.connect(":memory:")), "scene_market",
                            "cat_l1_id", "INTEGER DEFAULT 0") is False
    assert D._ensure_column(_Cur(sqlite3.connect(":memory:")), "scene_market",
                            "cat_l1_id", "INTEGER DEFAULT 0", strict=True) is False


def test_repair_migration_registered_mgmt_only():
    reg = {m.version: m for m in D._MIGRATIONS}
    assert "202611181200" in reg
    mig = reg["202611181200"]
    assert mig.domains == ("mgmt",) and mig.name.endswith("repair-mgmt")
    assert mig.kind == "safe"
    assert "202611181201" not in reg, "视图重建迁移应已摘除（无读方 + 目标拓扑无权限）"


def test_repair_plan_is_mgmt_only():
    plans = {p[0]: p for p in D._CATEGORY_COLUMN_PLANS}
    assert set(plans) == {"mgmt"}
    assert {c for c, _ in plans["mgmt"][2]} == {"cat_l1_id", "cat_l2_id"}
    assert plans["mgmt"][1] == "scene_market"


def test_repair_fn_adds_columns_on_sqlite(monkeypatch, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "repair.db"))
    conn.execute("CREATE TABLE scene_market (id INTEGER PRIMARY KEY, name TEXT)")
    conn.commit()
    monkeypatch.setattr(D, "db", conn)
    monkeypatch.setattr(D, "_owned_skip", lambda *a, **k: False)

    D._fn_category_columns_repair("mgmt")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(scene_market)").fetchall()]
    assert {"cat_l1_id", "cat_l2_id"} <= set(cols)
    D._fn_category_columns_repair("mgmt")
    assert len([c for c in cols if c.startswith("cat_")]) == 2


def test_repair_fn_rejects_unknown_domain(monkeypatch):
    with pytest.raises(RuntimeError):
        D._fn_category_columns_repair("insight")


def test_repair_fn_uses_raise_on_guard():
    src = (REPO / "src" / "api" / "db_setup.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_fn_category_columns_repair")
    calls = [n for n in ast.walk(fn)
             if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_ensure_column"]
    assert calls, "未找到 _ensure_column 调用"
    for call in calls:
        kw = {k.arg: k.value for k in call.keywords}
        assert getattr(kw.get("raise_on_guard"), "value", None) is True, \
            "_fn_category_columns_repair 的 _ensure_column 必须传 raise_on_guard=True"


def test_legacy_migration_is_mgmt_only_and_declares_domain():
    reg = {m.version: m for m in D._MIGRATIONS}
    assert reg["202611171846"].domains == ("mgmt",)
    src = (REPO / "src" / "api" / "db_setup.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    reg_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "register_migration"
                 and any(getattr(k.value, "value", None) == "202611171846" for k in n.keywords)]
    assert reg_calls and any(k.arg == "domains" for k in reg_calls[0].keywords), \
        '202611171846 必须显式声明 domains=("mgmt",)，不能靠缺省值'
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "_fn_category_dict_and_tags")
    tables = {n.value for n in ast.walk(fn)
              if isinstance(n, ast.Constant) and n.value in ("scene_market", "skill")}
    assert tables == {"scene_market"}, f"该迁移不得碰 runtime 属主的表: {tables}"


def test_tags_backfill_failure_propagates(monkeypatch, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "backfill.db"))
    conn.execute(
        "CREATE TABLE scene_market (id INTEGER PRIMARY KEY, name TEXT,"
        " cat_l1_id INTEGER DEFAULT 0, cat_l2_id INTEGER DEFAULT 0, tags TEXT DEFAULT '')")
    conn.commit()
    monkeypatch.setattr(D, "db", conn)
    monkeypatch.setattr(D, "_owned_skip",
                        lambda tbl, what: tbl == "grape_t_category_dict")

    import src.domains.mgmt.user.db as MU

    def _boom():
        raise RuntimeError("backfill boom")

    monkeypatch.setattr(MU, "backfill_scene_market_legacy_tags", _boom)
    with pytest.raises(RuntimeError, match="backfill boom"):
        D._fn_category_dict_and_tags()


def test_ensure_column_is_idempotent():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id INTEGER)")
    cur = conn.cursor()
    D._ensure_column(cur, "t", "x", "INTEGER DEFAULT 0")
    D._ensure_column(cur, "t", "x", "INTEGER DEFAULT 0")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(t)")]
    assert cols.count("x") == 1


def test_skill_columns_are_owned_by_baseline_migration():
    reg = {m.version: m for m in D._MIGRATIONS}
    assert "202611210001" in reg, "补 skill 列的迁移不见了（rebase 冲突可能吞掉它）"
    assert reg["202611210001"].domains == ("runtime",)
    assert reg["202611210001"].name.endswith("skill-classification-columns")
    assert callable(reg["202611210001"].post_check)

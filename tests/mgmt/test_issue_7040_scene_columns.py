"""Issue #7040 R1/R2：锁序契约成文 + 场景列探测移出 db_lock、每进程只探测一次。"""
from __future__ import annotations

from pathlib import Path

import src.domains.mgmt.pipeline_config as pl

REPO = Path(__file__).resolve().parents[2]
LOCK_DOC = REPO / "docs" / "lock-ordering.md"


class _ColumnsCursor:
    def __init__(self, counts):
        self.counts = counts
        self._rows = [("scene_id",), ("name",), ("description",), ("nodes_json",),
                      ("onboarding",)]

    def execute(self, sql, params=None):
        if "SHOW COLUMNS" in sql.upper():
            self.counts["show"] += 1
            self._rows = [("scene_id",), ("name",), ("description",),
                          ("nodes_json",), ("onboarding",), ("display_name",)]
        else:
            self._rows = [("s1", "n1", "d1", "[]", "repo-onboarding", "disp")]
        return self

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return None


class _ColumnsDB:
    def __init__(self, counts):
        self.counts = counts

    def cursor(self):
        return _ColumnsCursor(self.counts)


class _IdentityDB(_ColumnsDB):
    """模拟 _OwnerDB：对象身份不变，真实连接身份由 connection_identity 给出。"""

    def __init__(self, counts, identity):
        super().__init__(counts)
        self.identity = identity

    def connection_identity(self):
        return self.identity


class _CountLock:
    def __init__(self):
        self.held = 0

    def acquire(self, timeout=None):
        self.held += 1
        return True

    def release(self):
        self.held -= 1

    def __enter__(self):
        self.held += 1
        return self

    def __exit__(self, *exc):
        self.held -= 1


class _FlakyLock(_CountLock):
    """前 deny_times 次取锁失败，之后成功；模拟 db_lock 启动期被长临界区占用。"""

    def __init__(self, deny_times):
        super().__init__()
        self.deny_times = deny_times

    def acquire(self, timeout=None):
        if self.deny_times > 0:
            self.deny_times -= 1
            return False
        self.held += 1
        return True


def test_lock_ordering_doc_pins_contract():
    assert LOCK_DOC.is_file(), "docs/lock-ordering.md 必须存在"
    text = LOCK_DOC.read_text(encoding="utf-8")
    assert "db_lock → event_lock → 域级 owner_lock" in text
    assert "ABBA" in text
    assert "2026-11-19" in text


def test_module_docstrings_reference_contract():
    for mod in ("src/kernel/session_manager.py", "src/kernel/owner_db.py"):
        text = (REPO / mod).read_text(encoding="utf-8")
        assert "db_lock → event_lock → 域级 owner_lock" in text, mod
        assert "docs/lock-ordering.md" in text, mod


def test_show_columns_runs_once_per_process(monkeypatch):
    counts = {"show": 0}
    lock = _CountLock()
    db = _ColumnsDB(counts)
    monkeypatch.setattr(pl, "_SCENE_COLUMNS_CACHE", None)
    monkeypatch.setattr(pl, "_SCENE_COLUMNS_CACHE_KEY", None)
    monkeypatch.setattr(pl, "_db", lambda: (db, lock))

    first = pl._get_scene_columns()
    second = pl._get_scene_columns()

    assert first == second
    assert counts["show"] == 1, "SHOW COLUMNS 每进程只应探测一次"


def test_columns_cache_reprobes_when_connection_identity_changes(monkeypatch):
    counts = {"show": 0}
    lock = _CountLock()
    identity = {"v": (0, 1)}
    db = _IdentityDB(counts, identity["v"])
    monkeypatch.setattr(pl, "_SCENE_COLUMNS_CACHE", None)
    monkeypatch.setattr(pl, "_SCENE_COLUMNS_CACHE_KEY", None)
    monkeypatch.setattr(pl, "_db", lambda: (db, lock))

    pl._get_scene_columns()
    assert counts["show"] == 1
    identity["v"] = (1, 2)
    db.identity = identity["v"]
    pl._get_scene_columns()
    assert counts["show"] == 2, "连接代次变化必须重新探测列，不能套用旧库列集合"


def test_failed_probe_is_not_cached(monkeypatch):
    counts = {"show": 0}
    db = _ColumnsDB(counts)
    lock = _FlakyLock(deny_times=1)
    monkeypatch.setattr(pl, "_SCENE_COLUMNS_CACHE", None)
    monkeypatch.setattr(pl, "_SCENE_COLUMNS_CACHE_KEY", None)
    monkeypatch.setattr(pl, "_db", lambda: (db, lock))

    assert pl._get_scene_columns() == set(), "取锁超时降级为空列集合"
    assert pl._SCENE_COLUMNS_CACHE is None, "探测失败不得把空集发布进缓存"
    assert pl._get_scene_columns() == {
        "scene_id", "name", "description", "nodes_json", "onboarding", "display_name"}
    assert counts["show"] == 1, "失败后下次调用必须重新探测"


def test_query_scenes_reads_columns_outside_db_lock(monkeypatch):
    counts = {"show": 0}
    lock = _CountLock()
    observed = {}

    def _columns():
        observed["held"] = lock.held
        return {"display_name", "created_at"}

    monkeypatch.setattr(pl, "_db", lambda: (_ColumnsDB(counts), lock))
    monkeypatch.setattr(pl, "_get_scene_columns", _columns)

    pl._query_scenes_from_db(repo_key="gitcode:o/r", q="x")

    assert observed.get("held") == 0, "列集合必须在 db_lock 之外取"
    assert counts["show"] == 0, "锁内不得再执行 SHOW COLUMNS"

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pytest

from src.kernel import migration_loader as ml


def test_load_returns_cached_module():
    m1 = ml.load_migration_module("001_channel_tables")
    m2 = ml.load_migration_module("001_channel_tables")
    assert m1 is m2, "sys.modules 缓存生效（同实例）"
    assert hasattr(m1, "upsert_installation"), "公开入口可导出"


def test_load_missing_module_raises_with_path():
    with pytest.raises(FileNotFoundError, match="scripts/migrations"):
        ml.load_migration_module("no_such_migration_999")


def test_failed_load_leaves_no_half_initialized_entry(tmp_path, monkeypatch):
    from src.kernel import migration_loader as _ml
    monkeypatch.setattr(_ml, "_REPO_ROOT", tmp_path)
    bad = tmp_path / "scripts" / "migrations"
    bad.mkdir(parents=True)
    (bad / "_boom_migration_test.py").write_text("raise RuntimeError('boom-on-exec')")
    name = "_boom_migration_test"
    import sys as _sys
    _sys.modules.pop(name, None)
    with pytest.raises(RuntimeError, match="boom-on-exec"):
        _ml.load_migration_module(name)
    assert name not in _sys.modules, "失败加载不得残留半初始化缓存"
    with pytest.raises(RuntimeError, match="boom-on-exec"):
        _ml.load_migration_module(name)

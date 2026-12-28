"""Issue #7518：user_feedback 字符集迁移（SQLite 空操作 + 注册口径）。"""

import os

os.environ["DEVOPS_DB_PATH"] = os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "test_sessions.db")
os.environ.setdefault("DEVOPS_DB_BACKEND", "sqlite")

from src.domains.mgmt.migrations import feedback_utf8mb4 as mig


def test_migration_metadata():
    assert mig.MIGRATION["version"] == "202612180001"
    assert mig.MIGRATION["domains"] == ("mgmt",)
    assert mig.MIGRATION["kind"] == "safe"
    assert callable(mig.MIGRATION["fn"]) and callable(mig.MIGRATION["post_check"])


def test_registered_in_db_setup():
    from src.api import db_setup
    versions = {m.version for m in db_setup._MIGRATIONS}
    assert "202612180001" in versions


def test_sqlite_is_noop():
    """SQLite 恒以 UTF-8 存文本：迁移不产生 DDL、不抛错。"""
    mig.convert_user_feedback_utf8mb4()
    mig.verify_user_feedback_utf8mb4()
import os

os.environ.setdefault("DEVOPS_DB_PATH", os.path.join(os.path.dirname(__file__), "..", "..", "data", "test_sessions.db"))

from src.kernel.session_manager import db, db_lock


def test_template_usage_table_exists():
    with db_lock:
        cols = [r[1] for r in db.cursor().execute("PRAGMA table_info(template_usage)").fetchall()]
    assert "template_id" in cols
    assert "user_key" in cols


def test_featured_templates_table_exists():
    with db_lock:
        cols = [r[1] for r in db.cursor().execute("PRAGMA table_info(featured_templates)").fetchall()]
    assert "platform" in cols
    assert "repo_full_name" in cols
    assert "category" in cols
    with db_lock:
        idx = [r[1] for r in db.cursor().execute(
            "PRAGMA index_list(featured_templates)").fetchall()]
        uniq = [db.cursor().execute(
            f"PRAGMA index_info({i})").fetchall() for i in idx]
    uniq_cols = {tuple(sorted(r[2] for r in u)) for u in uniq if u}
    assert ("platform", "repo_full_name") in {tuple(c) for c in uniq_cols}


def test_template_usage_table_retired():
    with db_lock:
        cols = [r[1] for r in db.cursor().execute("PRAGMA table_info(template_usage)").fetchall()]
    assert cols == []

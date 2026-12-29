"""Issue #7540 item 1: scene_market table rebuild must preserve every row/id.

The legacy SQLite rebuild created a 31-column table but copied with a fixed
24-column INSERT ... SELECT, so the INSERT failed after RENAME and the next
boot saw the empty new table with the target unique index and skipped the
rebuild permanently (market rows 1 and 11 disappeared).
"""
import sqlite3
import threading

from src.api import db_setup


def test_sqlite_rebuild_copies_rows_with_different_column_sets(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE scene_market (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            display_name TEXT DEFAULT '',
            version TEXT DEFAULT '1.0.0',
            description TEXT DEFAULT '',
            market_description TEXT DEFAULT '',
            icon TEXT DEFAULT '',
            category_id INTEGER DEFAULT 1,
            is_featured INTEGER DEFAULT 0,
            like_count INTEGER DEFAULT 0,
            source TEXT DEFAULT 'official',
            source_user_id TEXT DEFAULT 0,
            recommended_template VARCHAR(191) DEFAULT '',
            nodes_json TEXT DEFAULT '[]',
            onboarding TEXT DEFAULT 'repo-onboarding',
            tags VARCHAR(256) DEFAULT '',
            author VARCHAR(64) DEFAULT '',
            content_hash VARCHAR(64) DEFAULT '',
            obs_icon_key VARCHAR(256) DEFAULT '',
            is_active INTEGER DEFAULT 1,
            scope VARCHAR(32) DEFAULT 'official',
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        INSERT INTO scene_market (id, name, display_name, source, scope)
        VALUES (1, 'default', 'Default', 'official', 'official'),
               (11, 'cloud-native', 'Cloud Native', 'official', 'official');
        """
    )
    monkeypatch.setattr(db_setup, "db", conn, raising=True)
    monkeypatch.setattr(db_setup, "db_lock", threading.RLock(), raising=True)
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "sqlite")

    db_setup._rebuild_scene_market_unique()

    rows = conn.execute(
        "SELECT id, name, scope, repo_key, dislike_count, preset_custom_fields "
        "FROM scene_market ORDER BY id"
    ).fetchall()
    assert [(r[0], r[1]) for r in rows] == [(1, "default"), (11, "cloud-native")]
    assert all(r[2] == "official" and r[3] == "" and r[4] == 0 for r in rows)
    assert all(r[5] == "[]" for r in rows)
    idx_cols = set()
    for idx in conn.execute("PRAGMA index_list(scene_market)").fetchall():
        if idx[2]:
            cols = {r[2] for r in conn.execute(f"PRAGMA index_info({idx[1]})").fetchall()}
            if cols == {"name", "scope", "source_user_id", "repo_key"}:
                idx_cols = cols
    assert idx_cols == {"name", "scope", "source_user_id", "repo_key"}
    conn.close()

def test_sqlite_rebuild_restores_old_table_when_copy_fails(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE scene_market (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            scope TEXT DEFAULT 'official',
            repo_key TEXT DEFAULT ''
        );
        INSERT INTO scene_market (id, name, scope, repo_key)
        VALUES (1, NULL, 'official', '');
        """
    )
    monkeypatch.setattr(db_setup, "db", conn, raising=True)
    monkeypatch.setattr(db_setup, "db_lock", threading.RLock(), raising=True)
    monkeypatch.setattr("src.kernel.mysql_compat.get_db_backend", lambda: "sqlite")

    try:
        db_setup._rebuild_scene_market_unique()
        raise AssertionError("copy of NULL name into NOT NULL new table must fail")
    except Exception as exc:
        assert "NOT NULL" in str(exc).upper() or "IntegrityError" in type(exc).__name__

    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "scene_market" in tables and "scene_market_old" not in tables
    rows = conn.execute("SELECT id, name FROM scene_market").fetchall()
    assert rows == [(1, None)]
    conn.close()

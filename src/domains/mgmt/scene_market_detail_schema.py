from __future__ import annotations

PRACTICE_TABLE = "grape_t_scene_practice"
WISH_TABLE = "grape_t_scene_wish"
COMMENT_TABLE = "grape_t_scene_comment"

SEQ_COLUMN = "seq"
SEQ_COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"

_PRACTICE_INDEX = "idx_scene_practice_visibility"
_COMMENT_INDEX = "idx_scene_comment_scene_seq"
_COMMENT_UNIQUE_INDEX = "uq_scene_comment_scene_seq"

COMMENT_INDEXES = {_COMMENT_INDEX: False, _COMMENT_UNIQUE_INDEX: True}

_SCENE_PRACTICE_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_scene_practice (
    id          VARCHAR(64) PRIMARY KEY,
    scene_id    INTEGER NOT NULL DEFAULT 0,
    repo_key    VARCHAR(255) DEFAULT '',
    author_id   VARCHAR(64) DEFAULT '',
    author_name VARCHAR(64) DEFAULT '',
    title       VARCHAR(120) NOT NULL DEFAULT '',
    description TEXT,
    how_text    TEXT,
    result_text TEXT,
    status      VARCHAR(16) NOT NULL DEFAULT 'pending',
    useful_count INTEGER NOT NULL DEFAULT 0,
    created_at  VARCHAR(32) DEFAULT '',
    updated_at  VARCHAR(32) DEFAULT ''
)
"""

_SCENE_PRACTICE_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS " + _PRACTICE_INDEX
    + " ON grape_t_scene_practice (scene_id, status, created_at)"
)

_SCENE_WISH_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_scene_wish (
    id            VARCHAR(64) PRIMARY KEY,
    user_id       VARCHAR(64) DEFAULT '',
    user_name     VARCHAR(64) DEFAULT '',
    scene_name    VARCHAR(120) NOT NULL DEFAULT '',
    problem       TEXT,
    expected_flow TEXT,
    contact       VARCHAR(120) DEFAULT '',
    status        VARCHAR(16) NOT NULL DEFAULT 'submitted',
    created_at    VARCHAR(32) DEFAULT ''
)
"""

_SCENE_COMMENT_DDL = """
CREATE TABLE IF NOT EXISTS grape_t_scene_comment (
    id         VARCHAR(64) PRIMARY KEY,
    scene_id   INTEGER NOT NULL DEFAULT 0,
    user_id    VARCHAR(64) DEFAULT '',
    user_name  VARCHAR(128) DEFAULT '',
    content    TEXT NOT NULL DEFAULT '',
    seq        INTEGER NOT NULL DEFAULT 0,
    created_at VARCHAR(32) DEFAULT ''
)
"""

_SCENE_COMMENT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS " + _COMMENT_INDEX
    + " ON grape_t_scene_comment (scene_id, seq)"
)

_SCENE_COMMENT_UNIQUE_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS " + _COMMENT_UNIQUE_INDEX
    + " ON grape_t_scene_comment (scene_id, seq)"
)


def _backfill_comment_seq(cur) -> int:
    scenes = [r[0] for r in cur.execute(
        f"SELECT scene_id FROM {COMMENT_TABLE} "
        "GROUP BY scene_id, seq HAVING COUNT(*) > 1").fetchall()]
    changed = 0
    for scene_id in scenes:
        ids = cur.execute(
            f"SELECT id FROM {COMMENT_TABLE} WHERE scene_id=? "
            "ORDER BY created_at, id", (scene_id,)).fetchall()
        for pos, row in enumerate(ids, start=1):
            cur.execute(f"UPDATE {COMMENT_TABLE} SET seq=? WHERE id=?",
                        (pos, row[0]))
            changed += 1
    return changed


def ensure_scene_market_detail_tables(cur) -> None:
    cur.execute(_SCENE_PRACTICE_DDL)
    cur.execute(_SCENE_PRACTICE_INDEX_DDL)
    cur.execute(_SCENE_WISH_DDL)


def ensure_scene_comment_table(cur) -> None:
    from src.kernel.config import log
    from src.kernel.ddl_safety import ensure_column, table_columns

    cur.execute(_SCENE_COMMENT_DDL)
    if SEQ_COLUMN not in table_columns(cur, COMMENT_TABLE):
        ensure_column(cur, COMMENT_TABLE, SEQ_COLUMN, SEQ_COLUMN_DDL,
                      strict=True, raise_on_guard=True)
    changed = _backfill_comment_seq(cur)
    if changed:
        log.info(f"场景评论 seq 重建 {changed} 行（建唯一索引前消重）")
    cur.execute(_SCENE_COMMENT_INDEX_DDL)
    cur.execute(_SCENE_COMMENT_UNIQUE_INDEX_DDL)

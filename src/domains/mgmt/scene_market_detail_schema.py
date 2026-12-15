"""场景市场改版新表的单一 DDL 来源（Issue #6577）。

迁移（存量库启动补建）与新装库 ``db_setup._NEW_TABLES`` 都从这里取，避免两处
schema 漂移。场景实践与市场留言表都归 mgmt 域。
"""
from __future__ import annotations

PRACTICE_TABLE = "grape_t_scene_practice"
WISH_TABLE = "grape_t_scene_wish"

_PRACTICE_INDEX = "idx_scene_practice_visibility"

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


def ensure_scene_market_detail_tables(cur) -> None:
    """在既有游标上幂等建场景实践/市场留言表与索引用（迁移与 lazy 路径共用）。"""
    cur.execute(_SCENE_PRACTICE_DDL)
    cur.execute(_SCENE_PRACTICE_INDEX_DDL)
    cur.execute(_SCENE_WISH_DDL)

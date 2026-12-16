"""场景市场改版新表的单一 DDL 来源（Issue #6577）。

迁移（存量库启动补建）与新装库 ``db_setup._NEW_TABLES`` 都从这里取，避免两处
schema 漂移。场景实践、市场留言与用户评论表都归 mgmt 域。
"""
from __future__ import annotations

PRACTICE_TABLE = "grape_t_scene_practice"
WISH_TABLE = "grape_t_scene_wish"
COMMENT_TABLE = "grape_t_scene_comment"

# 评论插入序键（非公开字段）：表内 created_at 仅秒级，uuid7 缺库降级 uuid4 时
# 同秒评论无法靠时间+id 定序，列表/分页按 seq 倒序。
SEQ_COLUMN = "seq"
SEQ_COLUMN_DDL = "INTEGER NOT NULL DEFAULT 0"

_PRACTICE_INDEX = "idx_scene_practice_visibility"
# 序索引换名：旧库可能已有同名但列为 (scene_id, created_at) 的 idx_scene_comment_scene，
# CREATE INDEX IF NOT EXISTS 按名判存在不会重建，必须用新名落到 (scene_id, seq)。
_COMMENT_INDEX = "idx_scene_comment_scene_seq"
# 跨进程 seq 分配的兜底唯一约束：两个 server worker 并发 INSERT ... SELECT MAX+1
# 可能读到同一 MAX，撞号由本索引拒绝后重试。名字必须新，避免同名非唯一索引被跳过。
_COMMENT_UNIQUE_INDEX = "uq_scene_comment_scene_seq"

#: post_check 需要校验的索引：名字 → 是否要求唯一。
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

# seq 是插入序键（非公开字段）：created_at 仅秒级、uuid7 缺库降级 uuid4 时同秒评论
# 无法靠时间+id 稳定排序，列表/分页改按 seq 定序。索引从 (scene_id, created_at)
# 换成 (scene_id, seq) 以支撑该排序。
_SCENE_COMMENT_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS " + _COMMENT_INDEX
    + " ON grape_t_scene_comment (scene_id, seq)"
)

_SCENE_COMMENT_UNIQUE_INDEX_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS " + _COMMENT_UNIQUE_INDEX
    + " ON grape_t_scene_comment (scene_id, seq)"
)


def _backfill_comment_seq(cur) -> int:
    """给 seq 重复的存量场景按 (created_at, id) 重编号，返回改写行数。

    早期评论表没有 seq，旧行落默认 0；同场景多条旧行在建唯一索引前必须消重，
    否则 ``CREATE UNIQUE INDEX`` 失败、迁移永不盖章。只处理存在重复的场景，
    无重复的库启动时零写入。
    """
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
    """在既有游标上幂等建场景实践/市场留言表与索引用（迁移与 lazy 路径共用）。"""
    cur.execute(_SCENE_PRACTICE_DDL)
    cur.execute(_SCENE_PRACTICE_INDEX_DDL)
    cur.execute(_SCENE_WISH_DDL)


def ensure_scene_comment_table(cur) -> None:
    """在既有游标上幂等建场景评论表、``seq`` 列与索引用（迁移与新装库共用）。

    顺序不可换：``seq`` 补列早于建索引（旧表无列时建索引会失败），重复 seq
    消重早于建唯一索引（旧行全落 0 时唯一约束会失败）。
    """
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

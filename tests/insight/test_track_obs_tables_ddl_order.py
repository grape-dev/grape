"""迁移 202611300010 的 DDL 顺序约束（双轨审查：索引曾指向本迁移不建的表）。

背景：010 的 INDEXES 里有审计表 `created_at` 索引，但 TABLES 只建 7 张业务表。
存量库首跑会在 `CREATE INDEX ... ON grape_t_obs_track_audit` 处报「no such table」
（MySQL 1146 / SQLite OperationalError），整条迁移不盖章，013 也不会执行。
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from src.domains.insight.migrations import track_obs_tables as m  # noqa: E402
from src.domains.insight.track import ddl  # noqa: E402


def test_every_index_targets_a_table_created_by_this_migration():
    created = {name for name, _ in m.TABLES}
    missing = []
    for idx_name, stmt in m.INDEXES:
        hit = re.search(r"\bON\s+`?([A-Za-z0-9_]+)`?", stmt, re.I)
        assert hit, f"无法解析索引目标表: {idx_name}"
        if hit.group(1) not in created:
            missing.append((idx_name, hit.group(1)))
    assert not missing, f"索引指向本迁移不建的表: {missing}"


def test_audit_table_is_part_of_this_migration():
    created = {name for name, _ in m.TABLES}
    assert ddl.TABLE_AUDIT in created
    assert ddl.TABLE_AUDIT in m.EXPECTED
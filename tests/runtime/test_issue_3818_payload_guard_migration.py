"""Issue #3818：autopilot_payload_guard 表的存量迁移登记守卫。

合并顺序问题（PR #2172 复审发现）：本单迁移最初登记 ``202611250001``，与基线并行合入的
``repo-vcs-health-breaker-columns`` / ``events-cascade-compensation-columns`` /
``issue4339-events-payload-mediumtext`` 撞号。``register_migration`` 在导入期即判定撞号，
后登记的同号迁移会被版本表判为「已执行」而永久跳过 —— 存量库上台账表永远不会被建出来
（只剩调度器首次使用时的惰性建表兜底）。

本文件只锁两件事：版本号唯一、且就是与基线合流后的 ``202611250004``。
"""
from src.api import db_setup

GUARD_MIGRATION_NAME = "create-autopilot-payload-guard-table"
GUARD_MIGRATION_VERSION = "202611250004"


def test_payload_guard_migration_registered_once():
    ours = [m for m in db_setup._MIGRATIONS if m.name == GUARD_MIGRATION_NAME]
    assert len(ours) == 1, "台账表迁移应恰好注册一次"


def test_payload_guard_migration_version_is_unique():
    ours = [m for m in db_setup._MIGRATIONS if m.name == GUARD_MIGRATION_NAME]
    assert ours and ours[0].version == GUARD_MIGRATION_VERSION
    versions = [m.version for m in db_setup._MIGRATIONS]
    assert versions.count(GUARD_MIGRATION_VERSION) == 1, "迁移版本号必须唯一"
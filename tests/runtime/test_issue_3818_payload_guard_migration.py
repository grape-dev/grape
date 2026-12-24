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

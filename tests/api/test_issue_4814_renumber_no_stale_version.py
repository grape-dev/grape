from pathlib import Path

import src.api.db_setup as D
from src.domains.runtime.migrations import max_concurrent_source_columns as mig

OLD_VERSION = "202612040004"
NEW_VERSION = "202612040005"
MIG_NAME = "issue4814-max-concurrent-source-columns"


def test_old_version_not_registered():
    holders = [m.name for m in D._MIGRATIONS if m.version == OLD_VERSION]
    assert holders == ["issue4888-agent-tasks-failure-category"], (
        f"202612040004 的占用者应为 issue4888-agent-tasks-failure-category，实际: {holders}")
    assert MIG_NAME not in holders, f"撞号旧版本仍被 {MIG_NAME} 注册: {OLD_VERSION}"


def test_new_version_registered_with_postcheck():
    reg = {m.version: m for m in D._MIGRATIONS}
    m = reg.get(NEW_VERSION)
    assert m is not None, f"renumber 后的新号未注册: {NEW_VERSION}"
    assert m.name == MIG_NAME
    assert m.domains == ("runtime",)
    assert callable(m.post_check), f"{MIG_NAME} 必须带后置校验（#4814 容量门禁列存在性兜底）"


def test_migration_module_no_stale_old_version():
    src = Path(mig.__file__).read_text(encoding="utf-8")
    assert OLD_VERSION not in src, (
        f"迁移模块文件内仍残留旧版本号 {OLD_VERSION}（docstring/post_check 日志/"
        f"MIGRATION[\"version\"]），与 db_setup.py 注册面分叉——若改用 **MIGRATION 展开登记"
        f"将直接复现撞号")


def test_module_migration_dict_matches_registry():
    assert mig.MIGRATION["version"] == NEW_VERSION
    assert mig.MIGRATION["name"] == MIG_NAME

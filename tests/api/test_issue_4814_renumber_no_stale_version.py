# tests/api/test_issue_4814_renumber_no_stale_version.py
"""#4814 迁移 renumber（202611280005→202611280006）守卫：同 #3846 形态。

背景：本 PR 内 #4888 与 #4814 曾同时注册 202611280005，后登记者被版本表判
「已执行」永久跳过（全新环境两列不建，容量门禁断链）。renumber 后，模块文件内
（docstring / post_check 日志 / MIGRATION["version"]）不得再残留旧号——否则后人按
旧号 grep 排障被误导，且若改回 ``register_migration(**MIGRATION)`` 展开登记会
直接复现撞号（守卫只解析 db_setup.py 注册面时模块字典不在覆盖内，测试假绿）。
"""
from pathlib import Path

import src.api.db_setup as D
from src.domains.runtime.migrations import max_concurrent_source_columns as mig

OLD_VERSION = "202611280005"
NEW_VERSION = "202611280006"
MIG_NAME = "issue4814-max-concurrent-source-columns"


def test_old_version_not_registered():
    holders = [m.name for m in D._MIGRATIONS if m.version == OLD_VERSION]
    # 005 只允许 #4888 占用（本 PR 撞号事故的另一半）
    assert holders == ["issue4888-agent-tasks-failure-category"], (
        f"202611280005 的占用者应为 issue4888-agent-tasks-failure-category，实际: {holders}")
    assert MIG_NAME not in holders, f"撞号旧版本仍被 {MIG_NAME} 注册: {OLD_VERSION}"


def test_new_version_registered_with_postcheck():
    reg = {m.version: m for m in D._MIGRATIONS}
    m = reg.get(NEW_VERSION)
    assert m is not None, f"renumber 后的新号未注册: {NEW_VERSION}"
    assert m.name == MIG_NAME
    assert m.domains == ("runtime",)
    assert callable(m.post_check), f"{MIG_NAME} 必须带后置校验（#4814 容量门禁列存在性兜底）"


def test_migration_module_no_stale_old_version():
    """模块文件内（docstring/日志/MIGRATION 字典）不得再引用旧号（防展开登记回退撞号+误导排障）。"""
    src = Path(mig.__file__).read_text(encoding="utf-8")
    assert OLD_VERSION not in src, (
        f"迁移模块文件内仍残留旧版本号 {OLD_VERSION}（docstring/post_check 日志/"
        f"MIGRATION[\"version\"]），与 db_setup.py 注册面分叉——若改用 **MIGRATION 展开登记"
        f"将直接复现撞号")


def test_module_migration_dict_matches_registry():
    """模块字典与注册面同号同命（单一真相：字典侧漂移即红）。"""
    assert mig.MIGRATION["version"] == NEW_VERSION
    assert mig.MIGRATION["name"] == MIG_NAME

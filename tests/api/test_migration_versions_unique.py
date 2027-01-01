"""迁移版本号唯一性门禁。

背景：``grape_t_schema_migrations`` 以 version 作主键判「已执行」。两条迁移撞号时，
``register_migration`` 只打一行 ERROR 就继续（``src/api/db_setup.py``），第二次注册
的那条在运行时会被判「已执行」。

执行器的兜底并不完整，撞号的代价分三档：

1. **带 post_check 的迁移**：执行器会走 reconcile —— post_check 失败就重跑幂等迁移
   再盖章。看起来自愈，但代价是**每次启动都把这条 DDL 重跑一遍**，台账 name 列还会
   在两个名字之间抖动（同一 version 就一个 name 字段）。
2. **不带 post_check 的迁移**：``log.error`` 之后直接 ``continue`` → **永久跳过**，
   建表/补列从来没执行过，而启动日志除那一行 ERROR 之外一切正常。
3. **非幂等迁移**（数据回填 / REPLACE 语义）：每次启动重复执行，比跳过更糟。

本仓已经积累了三处活跃撞号（202612170003 / 202612180001 / 202612270003），
目前都落在第 1 档 —— 也就是每次启动都在重跑，没人发现。本用例把「version 唯一」
钉进 CI，让第 2、3 档永远没有机会发生。

注意扫描口径：直接读运行时注册表 `db_setup._MIGRATIONS`，而不是 AST 扫源码。
原因是迁移模块有两种注册形态 ——
  `register_migration(version="...")`     字面量直写
  `register_migration(**MIGRATION)`       模块常量（MIGRATION_VERSION / VERSION）
AST 只能稳定覆盖第一种，第二种会漏（202612270003 就是这么漏掉的）。
"""
from __future__ import annotations

from collections import defaultdict


def _registered_versions():
    from src.api import db_setup

    return list(db_setup._MIGRATIONS)


def test_migration_versions_are_unique():
    by_version: dict[str, list[str]] = defaultdict(list)
    for mig in _registered_versions():
        by_version[mig.version].append(mig.name)

    dup = {v: names for v, names in by_version.items() if len(names) > 1}
    assert not dup, (
        "迁移版本号撞号（同号只能登记一个 name；后注册者被判「已执行」，"
        "带 post_check 的会每次启动重跑、不带的永久跳过）："
        + "; ".join(f"{v} -> {names}" for v, names in sorted(dup.items()))
        + "。改用未占用号（日期+序号顺延）后再提交。"
    )


def test_migration_registry_is_not_empty():
    """防止 `_MIGRATIONS` 被改名/清空后上面的门禁变成恒真。"""
    migs = _registered_versions()
    assert len(migs) > 200, f"注册表规模异常（{len(migs)}），门禁可能已失效"


def test_every_migration_has_name_and_kind():
    bad = [(m.version, m.name, m.kind) for m in _registered_versions()
           if not m.name or not m.kind]
    assert not bad, f"迁移缺 name/kind: {bad[:5]}"

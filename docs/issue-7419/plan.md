# Plan：Issue #7419 — enqueue 用例直读加密 env_extra + 迁移双门基线漂移

## 决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| env_extra 读侧 | 裸 `json.loads` / 经 `decrypt_env_extra` | 后者 | 落库形态是 `enc:v1:` 信封（dev 无 cryptography 时信封内明文），产品读侧已有同一入口；测试自建解密会与信封格式变更脱钩 |
| 明文策略 | `heal` / `report` | `report` | 用例读侧不触发存量明文自愈写回（heal 会 commit 外层未提交事务，用例在 `db_lock` 段内取行） |
| 版本门 | 重跑基线脚本 / 最小增量补登记 | 后者 | 整体重跑会把 35 条未发布迁移冻结为「已发布」，污染发布门禁语义 |
| 索引门 | 加入 `LEGACY_INDEX_DDL_FROZEN` / 注册式补齐 | 后者 | 老轨在 legacy-stamp 之后整段不跑，登记进冻结集只把「存量库缺索引」合法化 |
| 索引迁移粒度 | 两条索引一号 / 一条索引一号 | 后者 | 任一索引缺失只重跑它自己，版本台账可单独定位是哪条没建成 |
| 缺表环境 | fn 抛错不盖章 / 判表在位后留痕返回 | 后者 | 缺 `events` 的域库里索引无处可建，抛错只会每次启动重试刷 ERROR |

## 实现路径

1. `tests/runtime/test_issue887_skill_consistency.py`：enqueue 三件改为
   `decrypt_env_extra(row[0], task_id=tid, plaintext_policy="report")`，断言落在解密后的
   `GRAPE_BOUND_SKILL`；不再依赖前序用例改写模块/加密模式。
2. `tests/arch/migration_versions_baseline.json`：仅在 `versions` 增
   `202611280009 → issue5472-repo-host-failures`（该号按当时基线顺延取号、晚于快照生成后注册，
   已部分环境盖章不可改号）；`max_version` 保持 `202612060001`。
3. `src/domains/runtime/migrations/events_lookup_indexes.py`：两条注册式迁移
   `202612180001`（`idx_events_repo_issue_agent_status`）/ `202612180002`
   （`idx_events_created_at`），`kind="safe"`、`domains=("runtime",)`；DDL 列序与老轨原行一致，
   MySQL 侧显式带 `(191)` 前缀（三库拓扑下 mysql_compat 的自动前缀不生效）。
4. `src/api/db_setup.py`：注册上述两条迁移；从冻结老轨 `_create_indexes()` 删除这两条重复 DDL，
   `LEGACY_INDEX_DDL_FROZEN` 与 `_run_all_migrations()` 语义不动。

## 存量债边界

`202612140001`（issue6708 vs issue2075）与 `202612170002`（#7083 vs issue6880）两组同号异名来自
目标分支上其它单的合并，本单 Spec 未纳入、且改号属于迁移登记表的号段决策，故不在此处理；
其对应的 6 条守卫用例在目标分支上仍是红的（合并前后同数，本单未新增）。
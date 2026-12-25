# Issue #8022 需求文档

## 目标

补齐 worker 运行库 runtime 域 `distributed_locks` / `branch_guard_state` 的建表与硬校验，使 `grape git push` 分支守卫的租约/漂移校验真正执行，消除缺表导致的 fail-open 或静默降级。

## 范围

- `src/domains/runtime/distributed_locks_schema.py`：统一 ensure/verify 覆盖两表，复用 `schema_ddl` 的 DDL，保留 `GRAPE_SKIP_DB_INIT` 与表归属守卫。
- worker 启动自检与 `scripts/install-worker.sh` 安装/升级自检接入统一 ensure + 表存在性硬校验。
- `src/domains/runtime/engine/branch_guard.py` 缺表错误分类为 `schema-missing`，输出含表名/异常类型/原因码的结构化标记与可执行恢复指引，保持 fail-closed。
- 钩子模板文案变化递增 `HOOK_TEMPLATE_VERSION`。
- 测试覆盖缺表阻断、幂等补建、门禁跳过、守卫缺表分类与恢复路径。

## 不在范围

- 不改分支租约/漂移校验业务规则本身。
- 不新增表、列或迁移号。
- 不改 `configs/table_ownership.json` 的两表 runtime 归属。
- 不改 `run_domain_migrations()` 对 worker 角色的跳过语义。

## 验收标准

- 安装/升级自检发现两表缺失时阻断并输出可执行恢复指引，位于停旧进程之前。
- worker 启动自检缺表时幂等补建并 post_check，失败阻断启动。
- `GRAPE_SKIP_DB_INIT=1` 时安装/启动/ensure/迁移入口一致跳过，不产生 DDL。
- 缺表推送守卫 fail-closed，输出表名、异常类型、原因码与恢复指引。
- 统一 ensure 后租约/漂移校验可用；存量缺口可通过幂等入口修复。
- 相关测试通过。
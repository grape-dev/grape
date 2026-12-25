# Issue #8022 方案设计

## 设计

1. `distributed_locks_schema.py` 作为两表 ensure/verify 唯一实现：
   - `ensure_distributed_locks` 创建并校验 `distributed_locks` 与 `branch_guard_state`，缺失或旧表形态抛错不盖章。
   - `verify_branch_guard_tables` / `verify_distributed_locks` 做 post_check。
   - 增加模块 CLI `--ensure` / `--verify` 供安装脚本调用。
   - `startup_selfcheck` 统一处理 `GRAPE_SKIP_DB_INIT`、归属守卫与失败恢复指引。
2. worker 启动接入：
   - `agent.py` 的 `--self-check` 与 `main` 启动前执行 `startup_selfcheck`，失败阻断并输出恢复命令。
   - `grape_worker_server.py` lifespan 启动自检执行同一入口。
   - `session_manager` 既有本地库引导复用统一 ensure，日志调整为 fail-closed 语义。
3. `install-worker.sh`：
   - 新增 `_db_schema_check`，在停旧 worker 前执行 `python -m src.domains.runtime.distributed_locks_schema --ensure`。
   - 支持环境变量与 `runtime.env` 中的 `GRAPE_SKIP_DB_INIT`，跳过时不执行 DDL。
   - `_start_check` 运行时加载 `runtime.env`，与真实启动口径一致。
4. `branch_guard.py`：
   - 缺表异常识别具体表名，结构化输出 `tables`、`exception_type`、`reason_code=schema-missing`。
   - 审计明细增加 `missing_tables`。
   - 恢复指引给出 worker 重装/升级与 `python -m src.domains.runtime.distributed_locks_schema --ensure` / 迁移 202612190004、202612240004。
   - 保持 fail-closed，不引入放行开关；模板递增到 `2028-16`。

## 测试 seam

- 表 schema seam：`distributed_locks_schema` 公开 ensure/verify/startup/CLI 接口。
- 守卫 seam：`branch_guard.hook_main` / `acquire_branch_lease` / `preflight_push` 公开返回体与 stderr/审计。
- 安装脚本 seam：`install-worker.sh` 的 `_db_schema_check` 函数（通过已有 harness 抽取实测）。
# Issue #7422 — 实施计划

## 改动落点
1. `src/domains/runtime/lock_store.py`（新增）
   - 只读异常分类 `is_readonly_error`（SQLite `sqlite_errorcode & 0xFF == 8` 与
     只读数据库/事务文案）；
   - worker 本地可写降级库 `fallback_path` / `fallback_tx`（`distributed_locks`
     与 `branch_guard_state` 表按既有 DDL 幂等建表）；
   - 进程内降级态 `mark_degraded` / `is_degraded` / `degraded_state` / `reset`。
2. `src/domains/runtime/public/__init__.py`
   - `acquire/release/renew/cleanup_distributed_lock` 统一包一层
     `_run_with_lock_store`：主事务只读异常 → 标记降级 → 同一套 SQL 在 worker
     本地降级库重试，保持 `src/kernel/lock.py` → `pipeline` 端口单一路径；
   - 新增 `distributed_lock_store_state()` 暴露降级事实。
3. `src/domains/runtime/engine/branch_guard.py`
   - 只读异常在 `acquire_branch_lease` / 状态读写 / `_peek_holder` / release 路径
     识别：切降级库并回带 `reason_code=lock_store_readonly`；
   - `_fail_open` 结构化（`branch_guard_fail_open` 审计事件 + 脱敏日志 +
     stderr 原因码/异常类型），锁库只读走 `DEGRADED` + `degraded_allowed`；
   - `hook_main` 顶层兜底区分锁库只读（显式降级）与缺表/依赖/运行时异常，
     同一次 push 只发一次降级告警。
4. `src/domains/mgmt/auth/audit.py`
   - `EVENT_TYPES` 登记 `branch_guard_fail_open`（#7196 同通道）。
5. `tests/runtime/test_issue_7422_branch_guard_lock_readonly.py`
   - R4 三变体：只读锁库（DEGRADED + reason_code + 审计）、表缺失
     （schema-missing，fail-open 保留）、正常可写（获取/续期/互斥/漂移 PASS）；
   - R1 降级库切换实测（runtime 锁原语与 branch_guard 租约均可用）。

## 约束
- 不改 `distributed_locks` 表结构与迁移本体；
- 域逻辑不进 kernel；租约仍走 kernel port → runtime 锁原语；
- 降级库表结构复用 `schema_ddl` 既有 DDL，不新增第二套 schema；
- 不新增第二套审计事件名，复用 `branch_guard_fail_open`。

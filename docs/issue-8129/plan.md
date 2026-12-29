# Issue #8129 — 实施计划

1. `src/domains/runtime/lock_store.py`
   - 增加 `main_store_path` / `backend_name`；
   - 增加只读原因分类 `classify_readonly_cause` 与 `repair_action`；
   - 增加结构化 `diagnostics` 与主锁库可写探针 `probe_writable`；
   - 增加 `ensure_main_tables`：幂等建表并在自有路径权限不足时尝试 chmod 修复，只读时返回诊断。
2. `src/domains/runtime/engine/branch_guard.py`
   - `_lock_store_readonly_fields` 与 `_fail_closed` / `_audit_guard_blocked` 透传结构化诊断字段并输出 stderr 诊断行；只读继续 fail-closed。
3. `src/domains/runtime/engine/branch_guard_deps.py`
   - 只读探针在 acquire 成功后检查降级接管标记，避免降级库掩盖只读事实。
4. `src/domains/runtime/engine/dependency_check.py`
   - 增加 `probe_lock_store_health`、`ensure_lock_store_health`、诊断格式化；
   - 在 `validate_task_dependencies` 的 git agent 路径接入只读阻断诊断。
5. `src/domains/runtime/engine/agent.py`
   - 启动流程调用 `ensure_lock_store_health` 输出诊断/修复；
   - `--self-check` 检出只读并在输出中给出诊断与指引。
6. `scripts/install-worker.sh`
   - 增加 `_lock_store_check` 并在安装/升级启动前执行，输出健康状态或只读诊断与修复/重装指引。
7. 测试
   - 扩展 `tests/runtime/test_issue_7422_branch_guard_lock_readonly.py`：结构化诊断字段/审计、只读恢复后可写放行；
   - 新增 `tests/runtime/test_issue_8129_lock_store_diagnostics.py`：探针、任务前置阻断、修复入口日志、安装脚本自检输出。

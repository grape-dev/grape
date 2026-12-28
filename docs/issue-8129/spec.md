# Issue #8129 — 分支守卫 lock_store_readonly 阻断 push（worker 锁库只读）

## 目标
worker 运行时锁库只读时，pre-push 分支守卫保持 fail-closed，同时给出包含锁库路径、只读原因与修复动作的结构化诊断；worker 安装/升级/启动与任务前置自检能检出只读并尝试幂等修复或给出可执行恢复指引，使运行用户恢复锁库读写后租约与远端漂移校验正常放行，不再依赖 `--no-verify` 绕过。

## 范围
- In：`lock_store.py` 主锁库路径/写坏探测/只读原因分类/修复动作/幂等建表与权限修复；`branch_guard.py` 只读阻断结果与审计事件携带结构化诊断；`branch_guard_deps.py` 只读探针识别降级接管；`dependency_check.py` 锁库只读探针、任务前置门禁与启动/安装检查入口；`agent.py` 启动与 `--self-check` 接入；`scripts/install-worker.sh` 安装升级自检与指引；相关测试。
- Out：不取消 fail-closed、不默认 `--no-verify`、不改租约/漂移业务规则、不处理 #8022/#8096 缺表根因。

## 设计
- 锁库诊断字段：`code=lock_store_readonly`、`lock_store_path`、`lock_store_backend`、`readonly_reason`（`path_not_writable` / `filesystem_readonly` / `readonly_transaction` / `mysql_read_only_instance` / `database_readonly`）、`exception_type`、`repair_action`、`fallback_path`。
- 任务前置：git agent 任务在 `validate_task_dependencies` 探测主锁库可写性；只读时以含结构化诊断的 `DependencyError` 阻断任务启动。
- 启动/安装：worker 启动与 `--self-check`、`install-worker.sh` 调用 `ensure_lock_store_health`，先幂等建表并尝试修复自有文件权限，仍只读则输出结构化诊断与重装/升级指引；不阻断升级本身，便于升级修复运行包。
- 恢复：锁库可写后，分支守卫在每次租约获取前重置降级态，正常完成租约、互斥与远端漂移校验并放行。

## 验收
- [ ] 分支守卫只读阻断结果与审计事件包含锁库路径、只读原因、修复动作。
- [ ] 任务前置健康检查对只读锁库输出结构化诊断并阻断。
- [ ] 安装/启动自检可检出只读并尝试修复或输出指引。
- [ ] 锁库恢复可写后租约与漂移校验正常放行，不标降级。
- [ ] 新增只读检测、诊断字段、恢复路径与安装自检测试通过。

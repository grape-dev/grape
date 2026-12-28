# Plan — Issue #7867

1. `vcs_role_sync.py` 增加异步触发队列/去抖调度（可测试注入 `_spawn_async`）、仓库相关用户与用户候选仓库枚举、成员事件解析与处理、手工刷新函数。
2. 周期对账 `reconcile_vcs_roles`：复用 `probe_snapshot` 与 `project_snapshot`，输出 diff 报告，apply 复用快照收敛；last_run 写 authz meta；周期循环挂 mgmt 启动/停止生命周期。
3. 可观测 `sync_status` / `enforce_gate` 与 Prometheus 指标；authz 管理接口暴露状态；`authz_enforce_coverage.py` 增加同步门禁检查。
4. 触发接入：webhook 成员事件、org_repos bind/transfer、登录与 OAuth 钩子、repos 手工刷新端点（含审计）与 Dashboard 入口。
5. 测试：角色映射边界、同步触发与去抖异步性、对账 dry-run/幂等/状态语义、成员事件入队、手工刷新权限与审计、enforce 门禁。

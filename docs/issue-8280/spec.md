# Issue #8280 — pre-push 分支守卫 pulls list 超时 fail-closed 阻断合法推送

## 目标
pre-push 分支守卫查询 PR 状态（`grape git-repo pulls list`）超时时，不再直接归类为 `runtime-error` 阻断合法推送；查询具备可配置超时、有限重试与短时缓存，依赖故障返回独立原因码，并按 `fail_open` 配置决定放行（写审计）或阻断（给出明确原因）。

## 范围
- In：`src/domains/runtime/engine/branch_guard_deps.py` 查询参数配置；`src/domains/runtime/engine/branch_guard.py` 查询超时/重试/退避/缓存、故障分类、pre-push 与 preflight 的 fail-open 审计；`distributed_locks` / `branch_guard_state` 缺失时幂等初始化与 fail-open 降级；回归测试。
- Out：不改 PR 合并门禁与租约业务语义，不改平台 VCS API 超时策略。

## 设计
- 环境变量：`BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS`、`BRANCH_GUARD_PR_QUERY_RETRIES`、`BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS`、`BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS`、`BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS` 均无代码数值默认值；未配置或非法值（含负数）即关闭对应能力（超时不施加 `subprocess`/API timeout、不重试、重试间不 sleep、PR 查询缓存禁用、陈旧缓存回退禁用），显式配置正整数/非负数才启用对应行为，待决策登记见 `pending-values.md`。
- 原因码：token 与 CLI 两条 PR 查询路径共用单一分类判官；`timeout`/网络超时 → `dependency-timeout`；上游退出码非 0 / CLI 不可用 / 网络或上游错误 → `dependency-unavailable`；CLI stdout 返回 `{"error": ...}` 对象同样视为查询失败（按 `error_code`/`status_code`/错误文本归类），写 `outcome=error` 接口日志并进入同一重试/陈旧缓存/fail-open 链路，禁止当作「无 PR」缓存成功；响应非法 JSON 等仍为 `runtime-error`。
- 重试与缓存：token 与 CLI 路径统一复用同一重试、退避、超时与缓存策略；仅对 `dependency-timeout` / `dependency-unavailable` 做有限次重试与线性退避；成功结果按 `repo_key + head_branch` 缓存 `BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS` 指定的短 TTL（未配置则缓存禁用），依赖失败时仅允许回退到 `BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS` 显式指定的陈旧窗口内缓存结果（未配置则陈旧回退禁用），并记录结构化接口日志。
- fail-open：沿用 `BRANCH_GUARD_ALLOW_UNVERIFIED=1`；hook（acquire / check_push）与 preflight 对同一守卫故障原因集（`schema-missing` / `db-unavailable` / `dependency-unavailable` / `dependency-timeout` / `runtime-error`，由 `FAIL_OPEN_REASON_CODES` 单一常量派生）放行并写 `branch_guard_fail_open` 审计事件（`fail_open=true`、`allow_result=allowed`，显式携带 `repo_key`/`head_branch`），policy 阻断（漂移/PR 关闭等）不因该开关放行；默认 fail-closed 写 `fail_open=false` 审计与可定位原因码/修复指引。fail-open 结论行与修复指引按 `reason_code` 复用对应指引（超时给查询超时/重试/缓存调整指引，库不可用给运行库检查指引），不再一律提示重装 worker；共享修复指引只保留修复步骤，放行/阻断结论由 fail-open/fail-closed 输出按实际结果拼接，避免同一输出同时声明放行与默认阻断。
- 锁表缺失：复用 `distributed_locks_schema.ensure_distributed_locks` 幂等补建，`lock_store.ensure_main_tables` 幂等确保；无法修复时按 `fail_open` 配置放行或阻断。

## 验收
- [x] pulls list 查询超时可通过环境变量配置，并具备有限重试与短时缓存。
- [x] 超时/依赖不可达返回独立 `reason_code`，不再是 `runtime-error`。
- [x] 依赖不可用时按 `fail_open` 配置处理：开启则放行并记审计；关闭则阻断并给出明确原因。
- [x] `distributed_locks` / `branch_guard_state` 缺失时幂等初始化；无法修复时按 `fail_open` 配置给出明确结论。
- [x] 新增超时/重试/缓存与锁缺失回归测试，现有相关测试通过。

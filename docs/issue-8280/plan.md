# Issue #8280 — 方案设计

## 改动点
- `branch_guard_deps.py`
  - 新增 PR 查询配置读取：`pr_query_timeout` / `pr_query_retries` / `pr_query_backoff` / `pr_query_cache_ttl` / `pr_query_cache_stale_ttl`，均无代码数值默认值；未配置或非法值（含负数）即关闭对应能力（`None`/`0`，陈旧回退与缓存均禁用），不回落任何未验证默认值，待决策登记见 `pending-values.md`。
- `branch_guard.py`
  - 新增 `REASON_CODE_DEPENDENCY_TIMEOUT = "dependency-timeout"`，并在 `_state_error_code` / `_reason_code_for_exception` / `_STRUCTURED_REASON` / `_STRUCTURED_REPAIR` 中登记。
  - 新增统一失败分类判官 `_pr_query_reason_code`：按异常类型族与 `error_code`/`status_code` 派生 `dependency-timeout` / `dependency-unavailable`；token（VcsApiClient）与 CLI（`_grape_pulls_list_page`）两条查询路径共用该判官。
  - 两条路径共用 `_fetch_pr_state_resilient` 的超时、有限重试、线性退避与短 TTL 缓存；成功结果按 `repo_key + head_branch` 缓存，依赖失败时回退到 `BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS` 显式指定的陈旧窗口内缓存（未配置则禁用）；`hook_main` 入口清空缓存；每次接口调用写结构化日志。
  - `_audit_guard_fail_open` 显式接收 `repo_key`/`head_branch`；`_handle_guard_failure` 与 `guarded_push` preflight 在 `BRANCH_GUARD_ALLOW_UNVERIFIED=1` 放行路径写 `fail_open=true` 审计事件并携带归属。
  - `_fail_closed` / `_check_state_unavailable` 为 `dependency-timeout` 给出超时与配置修复指引。
  - 锁表缺失沿用 `_repair_and_recheck_guard_deps` → `ensure_local_guard_tables` → `distributed_locks_schema.ensure_distributed_locks` 幂等补建，无法修复时走 `_handle_guard_failure` 按 `fail_open` 决策并审计。
- `tests/runtime/test_issue_8280_branch_guard_pr_query_resilience.py`
  - 覆盖可配置超时+重试成功、超时耗尽分类、上游失败分类、缓存命中/陈旧回退、hook fail-closed / fail-open 审计、锁表幂等初始化与缺表 fail-open。

## 风险与缓解
- 缓存陈旧：TTL 由 `BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS` 显式配置（未配置则缓存禁用），仅缓存只读查询结果，hook 入口清空；失败回退窗口由 `BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS` 显式限制（未配置则陈旧回退禁用），不再使用隐式倍数窗口。
- fail-open 绕过租约校验：仅显式 `BRANCH_GUARD_ALLOW_UNVERIFIED=1` 开启，强制写审计事件；默认保持 fail-closed。
- 重试放大延迟：未配置 `BRANCH_GUARD_PR_QUERY_RETRIES` 时不重试（单次尝试），显式配置后为有限次重试与线性退避，超时与次数均可配置。

# Task: Issue #4446 任务拆解

> TDD 顺序：先红（新增用例表达期望行为）→ 绿（实现）→ 重构（收敛文案/常量）。
> 每条任务独立可验证，提交按原子变更切分。

## T1 指标模块（kernel）

- [x] 新建 `src/kernel/release_guard_metrics.py`：`BRANCHES` 四枚举、`install(registry)`
      幂等、`observe_blocked(branch)` 计数 + 15min 滑动窗口 + 阈值告警、
      `window_count()` / `reset_window()`。
- [x] 用例：`tests/kernel/test_issue_4446_release_guard_metrics.py`（12 例：分桶计数、
      多 registry、未知归 other、阈值/夹取、窗口过期、注册点存在性）。
- 验证：`pytest tests/kernel/test_issue_4446_release_guard_metrics.py` → 12 passed。

## T2 断言与授权闸（runtime 域）

- [x] `release_guard`：原因常量 + hint 表；`authorize_cross_issue()` 三重条件与 fail-closed；
      `_audit_cross_issue()` 双写降级；`check_issue_consistency(with_reason=)` 兼容两元组。
- [x] 用例：`tests/runtime/test_issue_4446_release_guard_cross_issue.py` 中
      `authorize_*` / `check_*` 单元段。

## T3 契约字段与 7 个调用点（api 层）

- [x] 5 个请求模型加 `allow_cross_issue`；7 个 `_release_guard_reject` 透传；
      409 detail 增 `reason`/`hint`；失败记指标。
- [x] 端点用例：开关放行 + 审计行、目标不存在、探测异常、scope 不匹配、
      本单锚点回填放行、pulls create 口径、审计写失败不阻断、409 detail 结构、
      「7/7 调用点已透传」源码守卫。

## T4 审计表迁移

- [x] `src/domains/runtime/migrations/release_guard_audit_table.py`：幂等 DDL + 3 索引 +
      post_check；`db_setup.register_migration("202611260005", domains=("runtime",))`（001/002 属 base，003 归 #4445 改号、004 归 #3819，顺延续取 005）。
- [x] `configs/table_ownership.json` 登记归属 runtime。
- 验证：`pytest tests/api/test_migration_track_guard.py tests/api/test_table_ownership.py
  tests/kernel/test_check_destructive_ddl.py` → 50 passed。

## T5 回归与自审查

- [x] `test_issue_2225_release_guard.py` / `test_issue_4257_release_guard_link_chain.py` /
      `test_issue_3811_release_guard_domain_routing.py` 不改一字全绿（75 passed 含新增）。
- [x] 5 轴自审查 + 增量敏感扫描（仅 `origin/arch-weekly-11-ljt...HEAD`）。
- [x] 结论：`contracts/openapi_baseline.json` 不需重定基（endpoint 数未变）。

## 后续（另单）

1. 父子 / 关联关系自动放行（免开关）：待本开关上线后基于 `agent_tasks` 与 issue 关系评估。
2. grape-cli 仓 `--allow-cross-issue` 专属开关与详情参数。
3. 锚点判定语义（#4381 / #4257 / #4335 / #4329）由原单跟踪。
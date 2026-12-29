# Issue #8280 — 任务拆解

- [x] T1 `branch_guard_deps.py` 增加 PR 查询超时/重试/退避/缓存 TTL 配置读取
- [x] T2 `branch_guard.py` 增加 `dependency-timeout` 分类与 `_fetch_pr_state_via_grape` 重试/缓存/故障分类
- [x] T3 `branch_guard.py` fail-open 放行审计与超时阻断修复指引，覆盖 hook 与 preflight
- [x] T4 锁表缺失幂等初始化与 fail-open 行为回归验证
- [x] T5 新增 `tests/runtime/test_issue_8280_branch_guard_pr_query_resilience.py` 并运行相关测试
- [x] T6 QA 整改：CLI error 对象回归（CS3-06）、check_push `db-unavailable` fail-open 原因集同源（REQ-D14）、fail-open 分原因码修复指引（CS8-05）
- [x] T7 QA 整改：修复指引与放行/阻断结论分离（CS8-05）、`_repair_hint_for_reason` 单一来源（CS1-14）、fail-open 无阻断文案回归

# Issue #4963 方案设计

## 改动点

1. `src/domains/runtime/engine/branch_guard.py`
   - 新增原因码枚举与故障类别常量：`guard_port_unbound` / `guard_dependency_unavailable` /
     `guard_lease_rejected` / `guard_degraded_allowed`，`infra_dependency` / `validation_failure`。
   - `_unverified_lease` 返回 `reason_code` / `fault_class`；阻断文案含原因码、恢复指引、安全前提。
   - 新增 `_degraded_allow_safety`: 分支名与 `branch_guard_state` 锚点一致（同名分支 + 非空 anchor sha）才放行。
   - 新增 `_audit_degraded_allow`: 写 `branch_guard_degraded_push` 哈希链审计（失败降级为结构化日志，不阻断 push）。
   - `branch_locked` 返回体补 `reason_code=guard_lease_rejected` / `fault_class=validation_failure`。
   - 顶层兜底 `hook_main` 使用模块级当前分支记录，按同一安全前提裁决 cannot-verify 放行/阻断。
2. `src/domains/mgmt/auth/audit.py`
   - `EVENT_TYPES` 登记 `branch_guard_degraded_push`，避免审计事件被静默丢弃。
3. 测试
   - 新增 `tests/test_issue_4963_branch_guard_dependency_recovery.py`（原因码分类、安全前提、审计、顶层兜底）。
   - 更新 `tests/test_issue_2028_branch_guard_fail_open.py` 的两个显式放行用例，补充锚点前置条件。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 依赖故障默认策略 | fail-closed | 保持安全默认，防止未校验分支被放过 |
| 降级生效条件 | 显式开关 + 锚点一致 | 对应 Spec「分支名与锚点一致」，无锚点不放行 |
| 审计通道 | 哈希链审计 + 结构化日志兜底 | pre-push 为独立进程，审计写入可能不可用，兜底保证可追溯 |
| 真实校验失败 | 语义/返回值保持 fail-closed | 不扩大本 Issue 范围 |

## 风险与缓解

- 误把真实冲突当依赖故障 → 原因码/fault_class 严格分流，并加测试。
- 审计依赖 mgmt 域不可用 → 导入/写入异常全部吞掉并降级写结构化日志，不改变 push 结果。
- 改动影响正常 push → 只在 cannot-verify 分支变化，正常租约路径不变。
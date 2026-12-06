# Plan: Issue #5986 — 分支守卫 cannot-verify 降级

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| port 未绑定默认处理 | 继续 fail-closed / 自动装配后降级放行 | 自动装配后降级放行 | cannot-verify 属守卫自身依赖问题，不应阻断普通交付；真实风险由租约校验覆盖 |
| 日志分类 | 单一 reason / 分级 reason | 分级 reason | 满足「两条路径可区分、可检索」验收 |
| 环境变量 | 必需 / 兼容保留 | 兼容保留 | 不破坏既有运维习惯，但不再作为唯一出路 |

## 实现步骤
1. `_ensure_guard_ports_bound()` 保持现有 `contracts_wiring.ensure_bound()` 惰性装配；
   `acquire_branch_lease` 在 `PortNotBound` 时先调用它并重试一次。
2. `_unverified_lease()` 收敛为降级放行：
   - 默认 `reason=guard_unverified_degraded`；
   - `BRANCH_GUARD_ALLOW_UNVERIFIED` 显式设置时保留 `reason=guard_unverified_allowed`；
   - 返回 `ok=True, degraded=True`，stderr + 日志双通道告警（含 repo_key/branch/port）。
3. `hook_main` 顶层兜底的 `PortNotBound`：先尝试自动装配，再按降级放行（rc=0）。
4. 真实拦截日志：
   - 租约冲突 `branch_locked` → `reason=branch_lease_rejected cause=branch_locked`；
   - 远端漂移/PR 判定拒绝 → `reason=branch_lease_rejected cause=<verdict.reason>`。
5. 测试：
   - 新增 `tests/runtime/test_issue_5986_branch_guard_unverified_degrade.py` 三类回归；
   - 调整 `tests/test_issue_2028_branch_guard_fail_open.py` 中旧 fail-closed 断言。

## 验证命令
```bash
python3 -m pytest tests/test_issue_2028_branch_guard_fail_open.py \
  tests/runtime/test_issue_5986_branch_guard_unverified_degrade.py \
  tests/runtime/test_issue_2706_branch_guard_lease_fail_open.py -q
python3 -m pytest tests/runtime/test_repogit.py \
  tests/runtime/test_issue_3482_workspace_order.py \
  tests/runtime/test_issue_2245_git_writable.py -q
make lint && python3 scripts/check-arch.py
```
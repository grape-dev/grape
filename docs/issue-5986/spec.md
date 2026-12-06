# Spec: Issue #5986 — 分支守卫在 kernel port 未绑定时降级放行

> 发布来源：Issue #5986 评论 id 206952531（Issue Agent Spec）| Developability: ready

## Objective
- 分支守卫在「kernel port 未绑定（守卫自身依赖不可用，cannot-verify）」时不再默认
  fail-closed 阻断普通分支 push，而是先自动补齐端口装配、失败后明确降级放行并输出
  可区分告警；真实租约冲突/远端漂移仍拦截。
- 为什么：当前 `grape git push origin feat/xxx` 在 port 未绑定的仓库被系统性拒绝，
  只能靠 `BRANCH_GUARD_ALLOW_UNVERIFIED=1` 绕过，导致分支租约校验实际失效。
- 成功标准：未绑定仓库普通 feat 分支无需环境变量即可推送；真实租约违规仍拦截；
  两类路径日志可区分。

## Scope
### In Scope
- `src/domains/runtime/engine/branch_guard.py` 的 cannot-verify 分支
  （`hook_main`、`_unverified_lease`、`_ensure_guard_ports_bound` 调用链）。
- 区分两类失败语义：①「kernel port 未绑定」= 守卫依赖不可用；②「branch lease
  rejected / remote drift」= 真实租约冲突。
- 降级/放行与拦截的结构化日志（含 repo_key、branch、原因分类字段）。

### Out of Scope
- 不改分支租约本身的互斥/漂移判定规则。
- 不改 CLI（grape-cli）侧命令与 `--force-with-lease` 提示。
- 不改变 PR merged/closed 阻断策略。

## Technical Approach
1. `branch_guard.py` cannot-verify 处理收敛为「自动装配重试 → 仍失败则降级放行」，
   输出 `reason=guard_unverified_degraded` 可检索日志与 stderr 告警（保留修复指引）。
2. `_unverified_lease` 在 port 未绑定时返回 `ok=True, degraded=True`；保留
   `BRANCH_GUARD_ALLOW_UNVERIFIED` 兼容但非必需。
3. 真实租约冲突/远端漂移路径保持 fail-closed，日志带 `reason=branch_lease_rejected`，
   与降级路径区分。
4. 测试：新增 port 未绑定（放行+degraded）、port 已绑定但无租约（放行）、真实租约
   冲突/漂移（拦截）三类回归用例。

## Affected Modules
| 模块 | 改动类型 | 说明 |
|------|---------|------|
| `src/domains/runtime/engine/branch_guard.py` | 修改 | cannot-verify 降级策略、租约入口返回体、日志分类 |
| `tests/`（branch_guard 相关） | 新增/调整 | 三类场景回归用例 |

## Acceptance Criteria
- [ ] pipeline 未绑定的仓库上，`grape git push origin feat/xxx` 不设置
      `BRANCH_GUARD_ALLOW_UNVERIFIED` 也能成功
- [ ] 真实租约冲突（有效租约下的违规写）仍被拦截，并返回可读原因
- [ ] 「未绑定放行/降级」与「租约拒绝」两条路径日志可区分，含原因分类字段
- [ ] 覆盖回归用例：port 未绑定、port 已绑定但无租约、租约正常三类场景
- [ ] 所有现有测试通过

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 降级放行扩大未校验窗口 | Med | 仅在 port 无法装配时降级，真实租约/漂移仍拦截；告警明确降级原因与恢复指引 |
| 自动装配在钩子进程产生副作用 | Low | 复用现有 `contracts_wiring.ensure_bound()` 惰性装配，失败仅降级 |
| 日志字段变更影响既有检索 | Low | 保留原 reason 兼容，新增分类字段 |
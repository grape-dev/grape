# Spec：Issue #6521 — closed Issue + 关联 PR 可复核时放行复核类交办

> 目标分支：weekly-mys ｜ 来源 Spec 评论（Issue #6521 Spec Document）｜ 开发：coding-cli

## 目标
Issue 因合并 PR 自动关闭后，coding 对补合 PR 发起 QA 复核交办不再被 `issue_closed` 终态拒绝：
- 复核对象是 PR 而非 Issue。Issue 已关闭但关联 `pr_number` 指向的 PR 仍 `open`（可复核）、
  且目标为复核角色（`qa`）时自动放行派发，无需调用方另加后续语义标记；
- 关联 PR 已合并/关闭或无法确认时仍拒绝，但错误体给出 PR 维度归因；
- 仅凭 `pr_number`（无 `issue_number`）仍可直接按 PR 维度派发。

## 范围
### In Scope
- `src/api/a2a_dispatch_idempotency.py`：新增 `check_associated_pr_reviewable`（PR 生命周期归一 + 复核角色白名单 `A2A_REVIEW_AGENTS`）。
- `src/domains/runtime/routes/webhook.py`：closed 门禁分支增加「复核角色 + PR open」自动放行；拒绝响应补 `detail.associated_pr_number` / `detail.associated_pr_state` 与 PR 维度 hint。
- 契约（`contracts/a2a_handoff*.schema.json`）与 A2A 协议文档（`help/api/12-a2a.md`）同步。
- 新增测试覆盖新路径 + 既有 `issue_number` 路径回归。

### Out of Scope
- 不改 `pull_request_merged` 触发的 Issue 自动关闭策略本身（沿用 #5260 显式后续语义与结构化替代）。
- 不重构 A2A 事件总线 / 幂等 / 调度机制。

## 验收
- [x] closed Issue + 关联 PR open + `qa` → 派发成功、产生 A2A 事件，Issue 保持关闭（不回流）。
- [x] closed Issue + 关联 PR merged/closed/无法确认 → 仍按 `issue_closed` 结构化拒绝并带 PR 状态归因。
- [x] 非复核角色（`coding`）不受本次放宽影响。
- [x] 仅凭 `pr_number` 可派发（Issue 关闭亦不阻断）。
- [x] 既有 `issue_number`（open Issue）路径行为不变；相关回归测试通过。
- [x] 契约 / 文档同步；新增测试覆盖新路径。
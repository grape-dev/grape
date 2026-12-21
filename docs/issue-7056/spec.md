# Spec: Issue #7056 — PR 合入/权限/A2A 通道降级缺失

需求权威版本以 Issue #7056 评论 210686973（目标基线 weekly-mys）为准，本文只记录本分支的落地契约。

## Objective
给三条 Agent 写入通道（PR 评论、阶段审核点 pending-review、A2A 派发）补齐「通道不可用时显式降级 + 可机读诊断」，push/分支守卫输出区分「fail-open 跳过」与「正常通过」。根因修复（分支守卫 `distributed_locks` 缺表）已在 #7045 关闭，本单只做输出可辨识。

## Scope

### In Scope
1. `pulls comments create` 遇上游 405（PR 已合入/关闭）默认自动改投唯一关联 Issue 评论流并返回 2xx + `degraded=true` / `comment_target.used=true`；仅显式 `allow_merged_fallback=false` 才 fail-closed 返回 422 + `error_code=pr_comment_channel_closed`，body 明确「PR 评论未写入」+ 关联 Issue 号。
2. `issues pending-review` 的 403 统一携带稳定 `error_code` + 可执行 `next_step`：`review_scope_denied` / `repo_scope_mismatch` / `takeover_review_only` / `review_owner_mismatch` / `agent_not_devops`。
3. `pr_subscription_a2a_disabled` 回执追加 `degraded_actions`（结论回 PR 评论 / 从真实 Issue 流水线重发 / 用户指示后的节点派发）。
4. 分支守卫输出：fail-open 路径打印 `guard=fail-open (skipped) reason=...`，真实完成校验打印 `guard=passed`，不再都以 exit 0 呈现。
5. 文档：`openspec-review-runbook.md` Step 4 与 CLI 契约登记 405 与「已合入 MR 评论通道关闭」。

### Out of Scope
- 分支守卫根因修复（#7045）。
- 改 PR/Issue 号段解析规则（#6615）与 hex note_id 判据（#3608）。
- 改动能力矩阵本身；本单只让 403 可诊断。

## Acceptance Criteria
- [ ] PR 已合入后 `pulls comments create`：默认 2xx + `degraded=true` / `comment_target.used=true`，回退到唯一关联 Issue；显式 `allow_merged_fallback=false` 时 422 + `error_code=pr_comment_channel_closed`，明确「PR 评论未写入」与关联 Issue 号。
- [ ] `pending-review` 越权/scope 缺失返回体含 `error_code` + 可执行 `next_step`，不再是裸 403 文案。
- [ ] `pr_subscription_a2a_disabled` 回执含可执行 `degraded_actions`。
- [ ] push/分支守卫输出可区分 fail-open 跳过与正常通过。
- [ ] runbook 覆盖 405 与已合入 MR 评论通道关闭事实。
- [ ] 现有测试通过；新增用例覆盖上述降级路径。
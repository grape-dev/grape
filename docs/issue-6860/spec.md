# Spec：Issue #6860 — failed 终态需求的用户评论分型与自动恢复

## Objective
- `failed` 需求的普通用户评论不再被静默压进待补投队列：按 `events.failure_info` 分型后，
  平台/环境侧失败自动恢复一次并在原 Issue 说明；业务侧失败落人工并给出可见提示。
- `cancelled`（用户主动叫停）与 bot 评论行为不变。

## Scope
### In Scope
- 终态守卫的 `failed` 分支接入分型（只读 `events.failure_info` / `failed_node`，不新增字段或表）。
- 可重试：复用 `issue_resume_core`（置 processing → 从失败节点重派 → 按 seq 补投待处理评论），
  并在原 Issue 回帖说明失败分型、第几次自动重试、重派节点。
- 业务侧 / 无法分型：不重派，原 Issue 给出人工确认提示与待补投条数。
- 防抖：同需求同失败节点 10 分钟内只自动恢复一次；每单每 24h 自动恢复上限 2 次，超限落人工。

### Out of Scope
- `cancelled` 的终态排队语义；bot 自回声守卫；任务级重试策略（#6694/#6720/#6670）。
- 新增持久字段/表；跨渠道（飞书）通知。

## Acceptance Criteria
- [ ] `failed` + `failure_info.root_cause=timeout` 的普通评论 → 需求回 `processing`、重派失败节点、
      产生 `a2a_event`、原评论 `_terminal_suppressed.replayed=true`，Issue 出现「自动重试第 1 次」说明。
- [ ] `failed` + 业务侧失败（如 `RESULT_UNRELATED_OUTPUT`）→ 不产生新 `a2a_event`，Issue 出现人工确认提示与待补投条数。
- [ ] `failure_info` 为空的 `failed` 评论 → 落人工提示，不自动重派。
- [ ] `cancelled` 评论行为与改造前一致（回归项）。
- [ ] bot 账号评论仍不触发（自回声回归项）。
- [ ] 同节点 10 分钟内连续评论只恢复一次；24h 第 3 次自动恢复被拒并落人工、台账打标。
- [ ] 单测覆盖可重试 / 业务侧 / 空 failure_info / cancelled / bot 五条路径。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 业务侧失败被误判可重试 | High | 结果有效性错误码/分类优先判业务侧；`engine` 默认桶需结构化正向证据 |
| 坏引擎上反复重试 | Med | 同节点 10 分钟窗口 + 每单 24h 2 次上限 |
| 恢复同步调用阻塞评论处理 | Low | 复用既有 resume 核心（HTTP/A2A 短超时），异常降级为仅排队 |
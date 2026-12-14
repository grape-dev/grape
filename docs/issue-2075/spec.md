# Spec: Issue #2075 — 折叠承载 PR 合入后终结被折叠 Issue 并停止派单

> 评级 ready | 目标分支 weekly-mys | 关联 #1905（closed）/ #2022（open）/ #1918（open）

## Objective

承载（folded-in）PR 合入后，按 folded 关联反查被折叠 Issue，置为终态并抑制后续
A2A 派单；merge 事件缺失时由 coding 5b.4「已折叠终结」回报落同一抑制标记兜底。

## Scope

### In Scope

1. merge 事件接入：从 PR merged 事件取承载 PR 号，经 VCS API 确认 `merged=true` 后终结。
2. 双向反查：PR 正文 `folded-in:` 列表 + Issue 描述 `folded-into:<承载PR>`；Issue 侧
   本地描述扫描有界，不为每个 Issue 逐条发 VCS 请求。
3. 幂等终结：幂等键 = Issue 号 + 承载 PR 号；仅对仍处 active/processing 且 stage 未到
   done/pending_review/cancelled/awaiting_input 者置终态、写一条终结评论并关闭 VCS Issue。
4. A2A 派发前置守卫：webhook A2A 入口、`run_a2a_dispatch`（排队补发/重放）、
   redispatch 统一拦截已折叠终结目标并记 skip 原因；force 不豁免。
5. 兜底回报：coding 5b.4 回报「已折叠终结」时，复核承载 PR 已合入后落同一标记。
6. 回归测试：折叠 → 合入 fixture，覆盖回归 / 兜底 / 幂等，以及普通 PR 合入不变。

### Out of Scope

- 不改折入判定算法与载体 PR 侧 `folded-in` 语义；不关联 #2022 / #1918；不做历史 backfill。

## Technical Approach

新增独立终结登记表 `grape_t_folded_terminal`（runtime 域，主键
`(repo_key, carrier_pr, issue_number)`）；DDL 定义在
`src/domains/runtime/schema_ddl.py`，随 `src/api/db_setup.py` 的建表迁移在启动期
幂等创建，并在 `configs/table_ownership.json` 登记归属 runtime。终结/抑制/兜底
逻辑集中在 `src/domains/runtime/pr_issue_auto_close.py`。

与 Issue #6102 的 `grape_t_pr_issue_auto_close` 分表：同一 `(repo, pr, issue)`
可能同时存在普通「合入后自动关闭」登记，共用一张表会让 `reason`/`status` 两种
语义互相覆盖。终结表 `status` 覆盖 `pending` / `closing` / `notified` /
`closed` / `failed`，`source` 区分 `merge_event` / `coding_report`。

| 组件 | 行为 |
|------|------|
| merge hook | `run_pipeline` 在 `pull_request_merged` 处理关联 Issue 自动关闭之前，调用 `finalize_folded_on_merge`；一次 PR 查询确认 merged |
| 反查 | `resolve_folded_issues` 解析 PR 正文单行 `folded-in:` + 本地 active/processing Issue 的 `task_description` |
| 终结 | `finalize_folded_issue` 先判可变 → 登记终结行 `pending` → 状态置 completed + completed_reason=folded_merged + stage=done（推进方 issue）→ 评论 + 关闭；状态更新失败补偿删除标记 |
| 派发守卫 | `check_fold_terminal` 命中原标记即 `record_skip`；webhook、`run_a2a_dispatch`、redispatch 共用 |
| 兜底 | `complete_task` 的 coding 完成回报经 `consume_coding_fold_report` 复核 merged 后终结；否定语义与非 merged 只留痕 |

## Acceptance Criteria

- [x] 回归：承载 PR 合入后被折叠 Issue 进入终态，只写一条终结评论。
- [x] 兜底：屏蔽 merge 事件时 coding 5b.4 回报落同一标记并抑制后续派单。
- [x] 幂等：merge 重放、一 PR 折叠多单均不产生二次状态变更或重复评论。
- [x] 无 folded 关联的普通 PR 合入行为不变。
- [x] 终结不可由 agent 否定式自由文本触发（必须 merged 复核）。
- [x] 审计：终结状态迁移落 `folded_issue_finalize` 审计行，`detail` 带
      `outcome`（`ok` 全部落地 / `failed` 失败回退 / `partial` 部分完成待重试），
      失败路径（状态更新、评论、VCS 关闭）同样留痕，可事后还原自动终结过程。

## Risks & Mitigations

| Risk | Mitigation |
|------|------------|
| 误终结未真正交付的 Issue | 仅 VCS API 确认 `merged=true` 且 Issue 仍可变时终结；未确认只留痕跳过 |
| 评论风暴 | (repo, 承载 PR, Issue) 幂等登记，已存在即 noop |
| VCS/权限异常 | fail-open，只记日志不阻断主事件流水线 |
| 派发抑制误杀 | 仅 `reason=folded_merged` 的登记行参与短路；失败行不抑制，等待重试 |
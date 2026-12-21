# Plan：Issue #6880 — 事件分发四项缺陷

## 决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 自激抑制位置 | 主路由守卫 / 入口（预匹配前） | 入口 | 订阅预匹配在自循环/台账之前给 bot actor 派发 QA，晚于它的守卫拦不住已派发的任务 |
| 自激判据 | 仅 marker / marker + 账号 + 前缀 + 台账 | 后者 | GitCode 会净化 HTML 注释，marker 会 miss；台账按 comment id 精确对账兜底 |
| 双事件锚点 | head / note id / 两者组合 | 两者组合，无 note id 视为同 head 伴生 | 同 note 双投递需折叠，同 head 不同 note 仍需各自复审 |
| merged 归因 | body 文本 / 显式关系 + 结构化字段 | 后者 | 正文背景引用误归（#39802）；分支/标题是本仓 coding PR 的常规关联 |
| 归因存在性 | 不校验 / API + 本地卡片/状态 | 后者 | 不存在的编号（正文提及）不得触发派发 |
| issue 侧 merged 分支 | 仅靠 skill runbook / 服务端 prompt 注入 | prompt 注入 | runbook 在技能包，分发侧可保证每个 issue 任务都带核验项与结论落点 |

## 实现路径
1. `event_pipeline._note_self_dispatch_reason`：marker / bot 作者 / `[<Role> Agent]` 前缀 / 出站台账命中
   → 在 1.5 PR 订阅预匹配之前落 `event_skipped` 并短路。
2. `pr_note_dispatch_dedupe`（新模块 + 迁移 202612170002）：键 `(repo, pr, head_sha, note_id, agent)`；
   note id 缺失与具名 note 互为重复，不同具名 note 不判重；命中事件 failed/cancelled/timeout 允许抢占。
   派发入口在评论/PR update 事件建好事件行后调用；`note_hook_pr` 构建期预取其 PR head sha。
3. `event_pipeline.resolve_merged_issue_id`：显式来源（payload closing/linked、`pr_linked_issues`、
   `grape_t_pr_issue_auto_close.registered_issue_numbers`）；空时退回分支 `issue-N` / 标题 `#N`；
   不用 body 正文与 `issues` 交叉引用列表；候选逐个 `_merged_issue_exists`（API → 本地卡片 → issue_state）。
   无关联 → `event_skipped(merged_no_explicit_issue_link)`，不派发。
4. `prompt_builder`：issue agent 的 `pull_request_merged` 分支注入 merged_by / merged_at / 落点 sha /
   源 head sha / 目标分支 / 是否快进与结论落点约定。

## 测试
- `tests/runtime/test_issue_6880_pr_note_dispatch.py`：自激抑制（marker/bot/前缀/人工 note）、
  幂等折叠（同 note、伴生无 note id、不同 note、失败可重派）、merged 归因（忽略 body/`issues`、
  显式 closing、不存在拒绝、登记关联、无关联 skip）、issue 侧 prompt。
- 回归：#4385 / #5365 / #5480 / #4088 / #6141 / #496 / #6102 / #1579 / prompt_builder。
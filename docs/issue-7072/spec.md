# Issue #7072 Spec：a2a handoff 事件标题继承历史失败事件文案

> 权威 Spec 见 Issue #7072 评论（Issue Agent 发布）；本文为实现侧摘要。

## 目标

新建 `a2a_event` 的标题只承载本次交接语义，不得继承本 Issue 内任何历史事件
（尤其 `runtime_blocked`、`skill_resolve_failed` 等失败事件）的标题文案。

## 现状

`a2a_dispatch` 与跨流水线交接都以 `_get_issue_title()` 作为 `a2a_event` 的 title。
该函数原取「最新一条 title 非空事件」的标题，只把事件类型名 / `A2A:` 前缀当占位。
当最新事件是 `runtime_blocked` 时，其失败回执文案（如「流水线节点执行失败，请及时跟进。」）
被当成 Issue 标题，随后写进新的 `a2a_event`，标题污染使下游按标题误判任务性质。

## 期望行为

- 标题来源只认 Issue 内容事件（`ALL_ISSUE_EVENTS`）；运行时/派发事件按类型整体排除，
  穷尽覆盖 `runtime_blocked`、`skill_resolve_failed` 及后续新增失败类型。
- 无 Issue 内容事件标题时回退 `issue_opened` 事件 payload 中的标题；仍无则返回空串，
  由调用方走固定模板（`A2A: <agent>`）。
- 回归 #3871（`skill_resolve_failed` 路径）保持通过。

## 验收

- [x] 最近事件为 `runtime_blocked` 时，新 `a2a_event` 标题不同于该失败事件文案。
- [x] 回归 #3871：最近事件为 `skill_resolve_failed` 时标题不被污染。
- [x] 普通 handoff（无失败前置事件）标题取真实 Issue 标题，改名后取最新标题。
- [x] `source_seq` / `target_agent` 结构化字段已由既有身份契约（#6563）持久化，可读出。
- [x] 现有测试通过，新增覆盖上述场景的回归测试。
# Spec: Issue #4933 — report_missing 级联取消后重派进程继承失效 token

> 复用 Issue Agent 已发布 Spec（评论 #204840842），本文件为 Coding 阶段落盘副本与实现补充。

## Objective

修复 report_missing / 补偿级联取消后触发的重派进程沿用失效 session token、任务仍停留
`cancelled`，导致链式节点无法 a2a handoff / tasks complete 自报、链条只能等用户手工
resume 的问题。成功标准：级联取消→重派后 token 有效、任务可执行、a2a/自报可自动续链。

## In Scope

1. 系统补偿级联取消（关联事件 `cascade_reason=report_missing_*`）时给任务写
   `resume-from-cascade` 标记，且不即时撤销 tk_（避免 retry 进程继承已失效 token）；
   用户主动终止（含 scheduler 反向回收 `cancelled→任务 cancelled`）不写标记。
2. 重派 / 自报把带标记的 `cancelled` 任务纠正为可执行态并**强制换发新 session token**。
3. a2a handoff 与 tasks complete 对「已落盘真实交付但被取消」的单据提供自动恢复路径。
4. 同 worker 关联链（同一 `issue_session_id`）跨单写入的隐式链内授权。
5. 级联取消→重派→a2a→自报全链路回归。

## Out of Scope

技能包文本、前端展示、非本仓凭据体系改造。

## Acceptance Criteria

- [x] 系统补偿取消写 `resume-from-cascade` 标记，tk_ 不即时撤销。
- [x] 重派/自报将 cancelled 纠正为可执行态并换发有效新 tk_（旧 tk_ 作废）。
- [x] Issue 已 cancelled 但上游交付已落盘时，a2a/自报自动恢复。
- [x] 同 `issue_session_id` 关联链跨单写入隐式放行（其余仍 409）。
- [x] 新增全链路回归用例通过，相关既有用例零回归。
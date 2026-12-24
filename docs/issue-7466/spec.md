# Spec: Issue #7466 — 开发者指令只认显式 token

## 背景与问题

评论事件入口把正文里的自然语言词当成开发者指令：纪要正文含「任务完成」即命中 `/done`，
评论被静默吞掉（不建事件、不派发、无回评），且 `confirm_issue_done` 副作用先于短路发生，
把单子写成 `stage=done` 死单。相关状态写入缺陷由 #7465 独立跟踪。

## 目标

- 只有显式命令被识别为指令；纪要/汇报类评论正文里的状态描述不再触发副作用。
- 指令命中先留痕，再执行副作用；回评按实际执行结果说明发生了什么。
- 汇报类单（标题 `[晨会]` / `[纪要]`、正文首行 `纪要：`）整条评论不参与指令解析，
  但支持 `@<bot>` 前缀作为显式触发通道。
- 指令命中的 `event_skipped.user_confirm_done` 在 Issue 详情对外可见。

## 范围

### In Scope

- `src/domains/runtime/developer_commands.py`：指令表只保留 `/done`、`/cancel`、`/resume`；
  逐行匹配，整行等于指令 token（忽略首尾空白、大小写、句末标点）才算命中；
  支持 `@<bot> /done` 形式显式触发。
- 中文自然语言词 `任务完成 / 完成任务 / 确认完成 / 取消任务 / 恢复任务` 移出词表。
- `src/domains/runtime/pipeline/event_pipeline.py`：指令处理抽成 helper，命中后先在 Issue
  回评，再执行 `confirm_issue_done` / `cancel_issue_task` / `issue_resume_core`；
  `cancel` / `resume` 回评按实际结果（含 noop / 续派失败）生成；
  `event_skipped` 记录带 `issue_id`。
- 汇报类评论豁免指令解析，`@<bot>` 前缀可显式覆盖豁免；其余继续走普通事件派发。
- `src/domains/runtime/routes/issues.py`：Issue 详情对外暴露 `skipped_events`，
  包含 `user_confirm_done` 等指令留痕 reason。
- 回归用例覆盖纪要正文、纯文本、显式 `/done`、正文中间 `/done`、bot 评论、
  标题/首行豁免独立生效、`@<bot>` 显式触发、cancel/resume 实际结果回评与详情可见性。

### Out of Scope

- `confirm_issue_done` 未命中仍写 `stage=done` 的状态更新缺陷（#7465）。
- 新增指令语义（`/pause`、`/assign` 等）。
- 调用方「纪要模板禁用任务完成」的临时规避回收。

## 验收标准

- 含「任务完成 / 完成任务 / 确认完成」的普通评论正常建事件、正常派发、有回评。
- 仅整行 `/done`（含 `/cancel`、`/resume`）触发指令；句子中间的 token 不触发。
- 指令命中后 Issue 留有可见回评，`event_skipped.user_confirm_done` 带 `issue_id` 且在 Issue 详情可见。
- `[晨会]` / `纪要：` 类汇报单评论不进入指令路径，但 `@<bot> /done` 可显式触发。
- `/cancel` `/resume` 回评与实际结果一致（noop 不宣称已取消/已恢复）。
- bot 评论不回归：仍不进入人类指令路径。
- 现有相关测试通过。

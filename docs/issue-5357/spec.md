# Issue #5357 Spec：A2A handoff 失败响应细分 task_cancelled / issue_closed

## 目标
让 `POST /api/a2a`（及 `grape a2a handoff`）的失败响应准确区分「当前任务被终止」
与「Issue 已关闭」，回填 `task_status` / `issue_state` 并给出可执行恢复指引，
调用方无需回查 `issues detail` 即可自助恢复。

## 现状问题
- `check_issue_closed` 把运行库 `issue.status=cancelled` 与真实 Issue closed 归并，
  导致任务被人工终止后 A2A 返回 `issue_closed`。
- 失败响应缺少 `task_status` / `issue_state`，也无恢复指引。

## 期望行为
1. 失败码细分：`task_cancelled`（任务终止）、`issue_closed`（Issue 关闭）；预留
   `task_failed` 同族码（failed 属可重试失败态，不拦截）。
2. 响应结构化回填 `task_status` / `issue_state`，并带 `reason_code` / `error_code`
   （`A2A_TASK_CANCELLED` / `A2A_ISSUE_CLOSED`，与 #5260 口径一致）。
3. `message` / `hint` 给出可执行恢复指引：
   - `task_cancelled`：重新触发该环节 / 人工恢复任务后重试；
   - `issue_closed`：先 reopen Issue 或新建 Issue 后再交办。
4. 保留 #4933 级联取消可恢复语义（上游已交付时放行）。
5. 同步更新 OpenAPI/help/响应契约描述；调用方 skill 速查表属技能资产仓另行跟进。

## 验收标准
- [ ] 任务终止 → `task_cancelled`，不再返回 `issue_closed`。
- [ ] Issue 关闭 → `issue_closed` 且 `issue_state=closed`。
- [ ] 两类响应均带 `task_status`（及 `issue_state`）与恢复指引。
- [ ] 两类失败场景有自动化测试，错误码断言明确区分。
- [ ] `task_failed` 预留且不误拦可重试的 failed 单据。
- [ ] issue_closed 语义与 #5260 一致。
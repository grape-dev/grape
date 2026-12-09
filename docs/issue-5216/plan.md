# Issue #5216 Plan

## 状态口径
- `issue_is_terminal(stage, status)`：`stage=done` 或 `status ∈ {completed,closed,cancelled}` 视为终态；`failed` / `processing` / 未调度（events=0）均非终态。
- 人工标记识别：`user_feedback.handler_name` 非空（仅 admin `PUT status` 写入）即人工；人工 `resolved/closed` 不被自动对账覆盖/回退。

## 对账（feedback_status.py）
- `sync_feedback_statuses`：读取 `handler_name`；非人工且当前 `resolved/in_progress` 时允许回退到推导状态；人工行只升不降。
- `sync_external_feedback_statuses`：外部 Issue `open` 时把「非人工 resolved」回退为 `open`，`closed` 时升级 closed；拉取失败跳过不改状态。

## 读接口（routes/feedback.py）
- `my_feedback` / `list`：新增 `issue_id` 出参，批量查内部 issue stage/status；外部行仅在 `status=resolved` 时拉取 open/closed 以判定待验证。
- 每项返回 `issue_stage` / `issue_status` / `issue_terminal` / `needs_verification`。

## 写接口
- `PUT /feedback/{fid}/status` 置 `resolved` 前查关联 Issue；已知非终态且未带 `confirm=true` → 409 + `needs_confirmation`，带确认则落库。

## 前端
- 详情/列表渲染 `issue_stage/issue_status`，`needs_verification` 显示「待验证」；新增 i18n `status_pending_verify` / `issue_live_status`，cacheVer 48 → 49。
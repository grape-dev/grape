# Issue #6139 Plan — 通知统一 + 失败终态 error 通知（一期）

## 改动文件

| 文件 | 改动 |
|---|---|
| `src/domains/runtime/im/notify.py` | `_CONV_NOTE_HEADERS` + `_write_conv_note`；`notify_issue_event_async`；`notify_issue_event` 增 `issue_title/pr_titles` |
| `src/domains/runtime/issues_center.py` | 三协程收敛为 `_run_notify_event`，原三函数保留为薄适配器 |
| `src/domains/runtime/engine/service.py` | `_notify_terminal_failure` + `FAILURE_ALERTED{epoch}` 标记；`fail_task` 末尾触发 |
| `tests/runtime/test_issue_6139_notify_unify.py` | 新增回归 |

## 关键设计

- **模板唯一实现**：`_write_conv_note(conv_id, kind, ...)` 复刻旧三协程文案
  （task 仅指引；awaiting/pending 带标题 + 正文），会话写失败不阻断扇出。
- **统一扇出**：`notify_issue_event_async` = `_issue_owner`（或显式 user_id）→ 模板 →
  `notify_user`；`_run_notify_event` 负责 `_im_notify_begin` 与 sent/skipped 计数。
- **失败通知**：`fail_task` 所有重试/换实例/沙箱/瞬时判定之后才触发，仅 `failed` 终态；
  `epoch = event_seq or task_id`，errors 落 `FAILURE_ALERTED{epoch}`，二次即短路。
  归属人优先 `notify_issue_event(kind=error)`；无归属人 `notify_repo_group(kind=error)`。
  内容含仓库/Issue/节点/失败原因/错误码/已重试次数，`event_url` 跳任务事件详情页。

## 验证

- `tests/runtime/test_issue_6139_notify_unify.py`
- `tests/runtime/test_issue_4158_notify_shadowing.py`
- `tests/runtime/test_repogit.py` / `test_issue_3482_workspace_order.py` / `test_issue_2245_git_writable.py`
- `make lint` 各棘轮脚本 + `python3 scripts/check-arch.py`

## 二期（独立 PR）

notify 端点瘦身为纯 IM 通知、响应字段收窄、`_agent_type` 删除、内部调用方迁移。
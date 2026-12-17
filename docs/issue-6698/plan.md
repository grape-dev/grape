# Plan — Issue #6698

## 方案

在 `task_access.py` 收敛用户面可见性谓词，list 过滤与 detail/status/takeover 守卫共用：

- `load_user_visibility(user)`：一次性预计算调用方锚点（管理员、任务所有者身份、
  可管理仓库候选键集合、自持凭据 id 集合与设备名集合），避免逐行查库；
- `task_visible(task, vis)`：按四锚判定单行可见，`has_runtime` 区分「无引擎绑定」
  与「本机直连 credential_id=0」；
- `ensure_task_user_access`：按 task_id 取任务 + runtime 归属信息后走同一谓词，
  拒绝走 `_deny_user_access` 并计入 `grape_runtime_task_access_denied_total`。

## 端点改造（`routes/runtime.py`）

- `get_task_status`：先 `ensure_task_user_access` 再读 result_text，越权与不存在同形 404；
- `list_runtime_tasks` / `list_credential_tasks`：SQL 左连 `agent_runtimes` 补齐
  凭据归属；请求方若自持该设备/凭据则整视图可见，否则按 `task_visible` 逐行过滤。
  保留 #4846 runtime_id=0 终态任务按事件侧引擎归属兜底。

## 不变量

list 返回的行要么来自调用方自持设备视图，要么通过 `task_visible`；detail 守卫
使用同一谓词，故「list 可见 ⇒ detail 可读」成立。

## 测试

`tests/runtime/test_issue_6698_task_read_visibility.py`：四锚放行、设备挂载、
非归属过滤与 404 同形、list ⊆ detail 不变量、status 不回 result_text。
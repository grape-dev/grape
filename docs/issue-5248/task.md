# Issue #5248 任务拆解（Task）

- [x] T1 令牌执行期自愈 + 续签端点
  - [x] `inspect_session_token` 暴露 `expires_at`
  - [x] `sync_task_session_token` 支持 `renew_window` 主动轮换
  - [x] `renew_task_session_token` 续签原语
  - [x] `POST /api/tasks/{task_id}/token/renew`
  - [x] claim 过期短路改可续签（`_get_task_token` 兜底）+ claim 主动续签
- [x] T2 引擎重启续跑强制重铸
  - [x] `runtime_recover_orphans` 对 recovered 任务 `sync(force=True)`
- [x] T3 已完成节点轻量交棒
  - [x] `TaskSelfCompleteBody.next_hop` + `_dispatch_next_hop`
  - [x] cancelled 已完成节点轻量交棒（不复活/不重跑）
  - [x] `a2a_redo_event` 放宽至 cancelled
  - [x] `a2a_endpoint` 取消门禁放行已完成节点（`node_work_completed`）
  - [x] 幂等：共用 `auto:{task_id}:{hop}` 幂等键，撞键不重复落产物
- [x] T4 回归测试
  - [x] `tests/runtime/test_issue_5248_token_renew_and_handoff.py`（9 用例）
  - [x] 相关既有测试：`test_issue_4933_cascade_resume.py` / `test_a2a_redo.py` /
        `test_session_token_reuse_snapshot.py` / `test_repogit.py` /
        `test_issue_3482_workspace_order.py` / `test_issue_2245_git_writable.py`
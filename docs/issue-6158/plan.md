# Plan — Issue #6158

## 数据层
- 新表 `grape_t_task_commit_bindings`：task_id(PK)/repo_key/workspace_id/task_sha/
  head_ref/base_ref/created_at/updated_at，runtime 归属。
- 新装库 `schema_ddl._AGENT_TASK_COMMIT_BINDINGS_DDL`；存量库注册迁移
  `202612080002`（CREATE TABLE IF NOT EXISTS + post_check 表在位）。

## 引擎层
- `src/domains/runtime/engine/commit_binding.py`：
  - `write_commit_binding(expected_old_sha)` CAS；`CommitBindingConflict`。
  - `read_commit_binding` / `commit_binding_view`（verified/unverified + 根因 + 恢复）。
  - `record_commit_binding_from_workspace`：从工作区解析真实 HEAD sha/ref 后写入。
- `repogit.worktree_head_ref`：读工作区当前分支（detached → 空串）。

## API / 消费侧
- 新路由 `routes/commit_binding.py`（`/api/tasks/commit-binding` POST/GET），
  main.py 挂载；会话 token 自动取 session_key，用户级身份需显式 task_id 且校验仓库作用域。
- `routes/tasks.py::get_current_task` 增补 workspace_id/task_sha/head_ref/base_ref +
  runtime_binding 三字段。
- `runtime.public.task_workspace_brief` 跨域只读口；`mgmt/repos.py::get_repo_workspace`
  支持 `?task_id=`。
- `agent.py` / `direct_executor.py`：建树成功后写绑定（失败仅告警，不回滚任务）。

## 测试
- `tests/runtime/test_issue_6158_commit_binding.py`：首写/读回、CAS 冲突与 head 前进、
  跨 task 保护、工作区缺失根因、真实 git 工作区入口、tasks current、API Key 作用域、
  repos workspace 过滤、本地未提交变更不伪造新 sha。

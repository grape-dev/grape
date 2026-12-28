# Plan: Issue #7705 — task 单活跃引擎会话与 lease session 隔离

## 1. 会话登记与互斥

- 新增 `src/domains/runtime/engine/engine_session.py` 与表 `grape_t_task_engine_sessions`（DDL 在 `schema_ddl.py`，db_setup 新装库建表；存量库惰性 CREATE IF NOT EXISTS）。
- `start_session_for_task(task_id, ...)` 在执行入口（`agent._execute_task_impl` / `direct_executor._execute_agent_inner`）调用，读取任务当前执行代次 `started_at` 并登记 active 会话：
  - 同任务已有 active 会话且代次不同 → 先标记旧会话 `aborted` 并释放其租约，再插入新会话；
  - 旧会话收敛后仍残留 active → 返回失败，执行入口 fail-closed；
  - 同代次重复登记幂等。
- `update_task_status` 写入任务终态时调用 `finish_session` 关闭匹配代次的 active 会话。

## 2. redispatch 终态前置判定

- `events._redispatch_event` 在解析任务后校验 `engine_session.has_active_session(task_id)`：
  命中 registry active 会话，或任务行处于执行中且 `runtime_session_id` 非空 → 409 `previous_engine_session_active` 拒绝重派；会话终态后放行。

## 3. workspace / branch lease session 维度

- `repogit` workspace lease 增加 `session_id` 字段：
  - `begin_workspace_lease` 在有效租约属于其它 session/任务时拒绝覆盖；
  - `release_workspace_lease` 校验 session_id 持有者归属；
  - `workspace_in_flight` / `ensure_issue_worktree` 支持 session_id，识别同任务其它 session 的 live lease 并 fail-closed 拒绝共用；
  - 执行入口把 `GRAPE_ENGINE_SESSION_ID` 注入任务 env，租约与分支守卫共用。
- `branch_guard` holder 变为 `task_id:session_id:进程holder`，支持显式入参或 `GRAPE_ENGINE_SESSION_ID`，同任务不同 session 互斥，释放按 holder 校验。

## 4. 测试

- `tests/runtime/test_issue_7705_engine_session_mutex.py`：旧会话收敛、收敛失败拒绝、幂等、终态关闭、workspace lease 隔离/释放归属、同任务不同 session in-flight、branch lease session holder、redispatch 409 与终态后放行。
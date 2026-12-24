# Spec: Issue #6723 — /tasks/lookup 归属校验走进程主库查 agent_runtimes 恒 1146

> 来源：Issue 评论中的 Issue Agent Spec（评级 ready）；本文件为开发侧存档，验收以 Issue 评论 Spec 为准。

## 目标
`GET /api/runtime/runtimes/{id}/tasks/lookup` 在三库拓扑下不再 500：归属校验与任务查询都读 runtime 域连接，非本凭据 runtime 仍 403。

## 根因
- `_require_runtime_owned()` / `_require_runtime_owned_uid()` 用 `session_manager.db`（mgmt 进程主库）查 `agent_runtimes`（owner=runtime）→ 1146 → 恒 500。
- 同端点 `service.lookup_task_by_event_seq` 缺失（#6375）→ 修完 1146 仍 AttributeError 500。

## 范围
- 两个归属校验函数改 `_domain_cursor("runtime")`，去掉 `db_lock`/`db` 直用。
- 补 `service.lookup_task_by_event_seq`：`agent_tasks` 纯 SELECT（事件对号 + queued 过滤 + 定向/共享池候选骨架），读走 `_rt_db`。
- 同族其它调用点（#3857 / #6646 / v2 兜底查询等）不在本单。

## 验收
- 归属校验无进程主库查 `agent_runtimes` 残留（限本单改动函数）。
- 既有 `tests/runtime/test_issue_520_bound_claim.py` lookup 用例（命中/未命中/他人 403/缺参 400/共享池）全绿，无 500/AttributeError。

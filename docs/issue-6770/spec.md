# Spec — Issue #6770 WORKER 会话下 runtime 任务/健康视图只读可用

> 需求来源：Issue #6770 正文、Spec 评论（id 209945831）。目标分支 `weekly-mys`。
> 方案取舍：Spec 倾向的 **方案 B（worker 会话只读端点）** 落地；方案 A
> （巡检专用 user_scope 凭据签发）不采用——B 不向 worker 环境扩散高权限凭据。

## 目标

消除定时巡检在 WORKER 会话（tk_）下获取任务粒度数据的整链阻断，使七列任务统计
（成功/失败/伪成功/超时/阻塞/取消/未终态）与单引擎健康详情可在巡检环境产出。

## 现状（缺陷）

- `GET /api/runtime/runtimes/{id}/tasks`（`list_runtime_tasks`）、
  `GET /api/runtime/admin/machine-health/{id}`（`machine_health_detail`）均
  `Depends(require_no_session_token)`，该依赖要求 `user_scope`；session_token（tk_）
  没有该能力 → 403，巡检只能降级到 event 粒度。
- `task_access.py` 只做任务级归属判定，未覆盖端点级 scope 闸门。

## 方案（B：worker 会话只读）

- 新增 `deps.require_runtime_read`：放行 worker 会话（tk_）与既有 user_scope 身份
  （JWT/API Key/internal）；接管会话（tko_）仍拒绝。
- worker 会话的数据范围收敛到**会话自身任务所在的 runtime**：
  `task_access.ensure_session_runtime_read` 以 `token.session_key → agent_tasks.runtime_id`
  为归属锚，跨 runtime 返回结构化 403（`RUNTIME_READ_FORBIDDEN`），任务尚未被设备
  认领返回 `RUNTIME_READ_UNBOUND`。
- 目标 runtime 与会话一致时，任务列表按整机视图返回（与既有 `task_logs` / `task_detail`
  对 tk_ 的信任口径一致：worker 已在同一台机器上执行任务）。
- 用户身份（JWT/API Key）保持账户级可见性谓词不变。

## 验收

- [x] worker 会话调用两个端点不再 403，返回自身 runtime 的任务/健康数据；
- [x] worker 会话跨 runtime → 403 且错误码明确（`RUNTIME_READ_FORBIDDEN` / `RUNTIME_READ_UNBOUND`）；
- [x] 用户身份可见性、接管会话拒绝行为不回归；
- [x] 现有测试通过，新增 `tests/runtime/test_issue_6770_worker_runtime_read.py` 覆盖授权边界。

## 范围外

- `feedback mine` 的 worker 语义（Spec Out of Scope：回传 event_seq 另行跟进）。
- machine-health **概览**（跨全引擎）：仍要求 user_scope，不给 worker 暴露全局引擎面。
- codearts-acp 实例 offline（#6097）、清单外引擎失败归因（业务侧）。
# Plan: Issue #6132

## 问题定位

`repo_base` fetch/clone 的磁盘故障文案（`No space left on device`）不含网络关键字
以外的专有判据，`classify_repo_base_error` 未单列磁盘分支 → 落入
`GIT_FETCH_NETWORK`；外层 `failure_info` 又按 `exit_code=-1` 归 `ProcessKilled`，
且失败 runtime 未打容量标记被继续派发。

## 实现步骤

1. `src/kernel/workspace_errors.py`（新增）
   - `WorkspaceErrorCode.GIT_DISK_FULL / WORKSPACE_NO_SPACE`；
   - `capacity_errno_reason(text)`：ENOSPC / EDQUOT / EIO 文本判据；
   - `is_capacity_error_code(code)`；不纳入只读判据。
2. `src/domains/runtime/engine/repogit.py`
   - 常量区再导出两码与 `capacity_errno_reason`（单一来源）；
   - `classify_repo_base_error`：超时之后、凭据之前增加磁盘判据 → `GIT_DISK_FULL`；
   - `ensure_repo_base` 异常兜底按磁盘文本选 `GIT_DISK_FULL`；
   - `worktree_add_error_code(stderr)`：容量类失败 → `WORKSPACE_NO_SPACE`，其余仍
     `WORKSPACE_WORKTREE_CONFLICT`；写入失败现场与 `mark_degrade_refused`；
   - 目录创建 / 基线 checkout 失败的容量文本同样记录 `WORKSPACE_NO_SPACE`；
   - `readonly_errno_reason` 保持不变。
3. `src/domains/runtime/agents/failure_info.py`
   - `_WORKSPACE_ERROR_CODES` 纳入两码；
   - `is_workspace_stage_error` 增加磁盘 errno 文本判据；
   - 归因仍为 `WorkspaceSetupError` + `phase=workspace`，保留 `upstream_error_type`。
4. `src/domains/runtime/engine/backend_health.py`
   - `CAPACITY_COOLDOWN_SECONDS`（默认 600s，env 可覆盖）与
     `CAPACITY_REASON_PREFIX="capacity:"`；
   - `_open_circuit_in_tx` 按容量 reason 选独立冷却；认领排除沿用 `claim_allowed`。
5. `src/domains/runtime/engine/service.py`
   - `_note_capacity_failure(task, error, error_code)`：识别容量文本/错误码后调用
     `note_backend_failure` 打容量标记；`fail_task` 在失败落库前调用。
6. `src/domains/insight/observability/events_view.py`
   - `_task_failed_detail`：把 `error_code` / `error_type` 补到 `task_failed.detail`
     前缀，再截前 200 字（保留 errno 原文）。
7. 测试 `tests/runtime/test_issue_6132_disk_capacity_errors.py`
   - 分类器网络用例不回归；ENOSPC/EDQUOT/EIO 双阶段码；failure_info 归因；
   - 容量冷却与 `claim_allowed=False`；detail 前缀；worktree add 容量码。

## 边界与风险

- 磁盘文本判据仅匹配明确 errno 文案；网络用例须继续返回 `GIT_FETCH_NETWORK`。
- 容量冷却独立且可被后续探活/成功上报提前恢复，不新增派发旁路。
- `readonly_errno_reason` 不含 ENOSPC/EIO，避免只读降级掩盖真错/双工作树。
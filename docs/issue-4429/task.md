# Task: Issue #4429

- [x] `repogit.py`：新增 `_self_heal_diverged_branch`（preserve → rebase → reset+am 重放 → 失败恢复）。
- [x] `repogit.py`：`_validate_issue_baseline` 分叉分支接入自愈并校验 behind=0。
- [x] `repogit.py`：`normalize_workspace_strict` / `workspace_strict_from_payload`；失败结果加
      `recovery_endpoint` / `recovery_example`（文本与结构化同构）。
- [x] a2a：`A2AHandoffBody.workspace_strict` + payload 归一，写入事件 payload 与
      `_env_extra`；跨流水线交办透传。
- [x] 任务 env：`build_task_env(workspace_strict=...)`；`event_pipeline` 入队与
      `direct_executor` 从 evt payload 兜底注入。
- [x] 新增 `POST /api/issues/{issue_id}/workspace/reset`（幂等 + 归档保留提交 + 审计）。
- [x] 新增 `tests/runtime/test_issue_4429_workspace_self_heal.py`。
- [x] 回归更新：2514 / ahead_guard / 4023 测试适配新语义。
- [x] `make lint`、`python3 scripts/check-arch.py`、相关 pytest 全绿。
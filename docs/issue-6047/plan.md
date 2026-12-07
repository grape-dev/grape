# Issue #6047 方案设计

## 单点改动
- `src/api/a2a_dispatch_idempotency.py`
  - `check_issue_lifecycle` 新增 `state_source` 归一：`vcs`（VCS closed）/
    `platform_task`（平台任务状态），原始来源存 `state_source_detail`。
- `src/domains/runtime/routes/webhook.py`
  - 生命周期门禁读取 `state_source` 并顶层透出；`detail` 同时保留归一来源与原始来源。
  - cancelled 门禁新增 force 逃生口：仅 `code=task_cancelled` 且 `issue_state=open`
    且 `force=true` 时放行；`issue_closed`（含 cancelled 但 VCS closed）一律拒绝。
  - 历史 `_a2a_issue_cancelled` 门禁复用同一放行标记，避免二次拦截。
  - `task_cancelled` hint 更新为 `force=true` 可重发 + VCS closed 需 reopen。
- `contracts/a2a_handoff_response.schema.json`、`docs/openapi/12-a2a.md`、
  `help/api/12-a2a.md`：补 `state_source` 字段与 force 语义。

## 关键设计
| 决策 | 选择 | 理由 |
|------|------|------|
| 来源字段 | 归一 `vcs`/`platform_task` + 原始 detail | 调用方分支稳定，审计仍可追细节 |
| force 条件 | 仅 cancelled 且 VCS open | VCS closed 不回退，VCS unknown 保守拒绝 |
| 批量 | 保持逐 Issue 调用 | 不改批量 API，逐 Issue 留痕即满足 |

## 风险与兼容
- 既有 VCS closed 仍返回 `issue_closed`，错误码语义不回退。
- 新增 `state_source` 为可选上级字段，不破坏旧调用方；`detail` 旧字段保留。
- force 仍走既有强制派发审计（`a2a_force_handoff`），不新增静默路径。

## 测试
- 新增 `tests/runtime/test_issue_6047_a2a_force_cancelled_state_source.py`：
  cancelled 来源与 hint、force 重发成功、VCS closed 拒绝、来源归一、批量逐 Issue。
- 回归 `tests/runtime/test_issue_5357_a2a_lifecycle_error_codes.py`。
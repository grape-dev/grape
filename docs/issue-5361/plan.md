# 方案设计 — Issue #5361

## 统一判定入口
`src/api/pipeline_status.py` 新增：
- `is_issue_terminal(stage, task_status, issue_state)`：单一终态判据（VCS closed/cancelled + 内部终态）。
- `resolve_stall_verdict(verdict, terminal)`：终态前置门，顶层停滞与 `observability.stall` 共同调用。

## 改动点
- `compute_stall_state` / `attach_stall_state` 接收 `issue_state`，末端经统一入口收口；`stalled_minutes` 保留原算值。
- `completion_mismatch` 新增 `terminal` 参数：仅抑制 `stage_not_advanced`，保留 `no_delivery` 诊断；`attach_completion_mismatch` 不再回写 `stalled`/`stall_state`。
- `load_pipeline_observability` / `attach_observability` 接收终态信息，`observability.stall.stalled` 与顶层同口径。
- `issues detail`、`issues pipeline`、`issues/{id}/pipeline` 读路径传入 Issue 原生 state（`check_issue_closed` / `_issue_state_labels`）。

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 终态门位置 | 统一入口最前部 | 单点维护，防两处再分叉 |
| stage_not_advanced | 迁移为 mismatch 诊断项 | 保留诊断信号，不复用 stalled |
| stalled_minutes | 保留原值 | 读侧契约不变 |
| 最新事件 completed | 不单独作为终态 | 否则破坏 #4902 运行中 stage_not_advanced 检测 |

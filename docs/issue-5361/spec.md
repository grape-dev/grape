# Issue #5361 — Issue 级 stalled/stall_state 终态短路与 observability 口径统一

## 目标
`issues detail` 读侧顶层停滞字段（`stalled`/`stall_state`/`stalled_minutes`/`mismatch_reasons`）加入终态前置门，并与 `observability.stall` 收敛为同一判定入口。

## 现状
已 closed 且 pipeline 最新事件 completed 的 Issue 仍返回 `stalled=true`/`stall_state=stalled`/`mismatch_reasons=["stage_not_advanced"]`，同一响应内 `observability.stalled=false`，下游 Agent 误读为任务卡死并触发无意义重派。

## 期望
1. Issue 原生 state 为 closed/cancelled（或内部 stage/task_status 已终态）时：`stalled=false`、`stall_state != "stalled"`、`mismatch_reasons` 不含 `stage_not_advanced`。
2. 顶层停滞与 `observability.stall` 共用统一终态前置门，消除口径分叉。
3. `stage_not_advanced` 仅作诊断项，不再复用 `stalled` 语义。
4. `stalled_minutes` 保留原算值，`stall_state`/`mismatch`/`mismatch_reasons` 结构与类型不变。

## 验收
- 终态短路：closed/cancelled 场景非 stalled 且无 `stage_not_advanced`。
- 运行中真卡死不漏报：非终态 + 末段 completed 超阈值仍 `stalled=true`。
- 读侧字段契约：字段结构与类型不变。

# 任务拆解 — Issue #5361

- [x] 新增终态判据与统一停滞判定入口（`is_issue_terminal` / `resolve_stall_verdict`）。
- [x] 顶层停滞计算接入终态前置门，保留 `stalled_minutes`。
- [x] `stage_not_advanced` 降级为诊断项，不再置 `stalled`。
- [x] `observability.stall` 接入同一终态门。
- [x] issues detail / pipeline 读路径传入 Issue 原生终态。
- [x] 回归测试：终态短路、运行中真卡死不漏报、读侧字段契约。

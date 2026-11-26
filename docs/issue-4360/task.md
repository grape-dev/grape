# Issue #4360 Task

- [x] T1 新增 `engine/takeover_window.py`：配置/active_key/占位查询/窗口决策/CAS 清理
- [x] T2 `service.claim_by_tag` 支持 `allow_queue`，默认排除 placeholder，认领前校验
- [x] T3 `event_pipeline._enqueue_pipeline_task` 支持 `takeover_placeholder`
- [x] T4 `run_a2a_dispatch` 派发前 hold + held/hold_running/window_passed 响应
- [x] T5 claim / A2A 请求体透传 `allow_queue`；local_claimer 接入
- [x] T6 `a2a_terminal_guard` / `a2a_dispatch_guard` 窗口语义与审计
- [x] T7 新增验收测试（默认关闭/可接管/placeholder 不可见/窗口/hold running/window_passed/单通道）
- [x] T8 运行 runtime 相关 pytest + `make lint` + `scripts/check-arch.py`

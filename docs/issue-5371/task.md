# Issue #5371 任务拆解

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 探测预算原语（`probe_total_budget` / `probe_remaining` / deadline 传递） | `src/domains/runtime/engine/probe_dispatch.py` | 完成 |
| 2 | ACP I/O deadline：`_send_bounded`、有界 `_acp_stderr_tail`、`_probe_step_timeout` | `src/domains/runtime/engine/agent.py` | 完成 |
| 3 | Windows 进程树级回收 `_terminate_proc_tree`（taskkill /T /F / killpg） | `src/domains/runtime/engine/agent.py` | 完成 |
| 4 | 注册后探测有界等待 `_run_registration_probe` + 未探引擎 fail 记账 | `src/domains/runtime/engine/agent.py` | 完成 |
| 5 | 在线态心跳落盘信号 `_touch_liveness_heartbeat` | `src/domains/runtime/engine/agent.py` | 完成 |
| 6 | daemon 心跳/日志停滞看门狗（树级终止 + 重启） | `scripts/start-worker.ps1` | 完成 |
| 7 | 新测试：总预算 / 裸 stderr.read 超时 / 孙进程回收 / 看门狗 | `tests/runtime/test_issue_5371_probe_budget.py` | 完成 |
| 8 | 回归：probe/insight/runtime/arch 既有用例 | `tests/` | 完成（既有分支漂移项与本 Issue 无关） |
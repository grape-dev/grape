# Task: Issue #7159

- [x] T1 `liveness.py`：新增执法到期判据 `enforcement_due` + `enforcement_max_seconds`
      （单点，任务侧/事件侧共用；`classify_progress` 保持唯一进展判据；`tool_open_since`
      透传，`tool_running`/`reasoning_idle` 不到期；下限只认时间、不累加巡查次数，
      env 覆盖不低于阈值）
- [x] T2 `scheduler.py`：判据入口换 `enforcement_due`；执法门改为「心跳缺失立即执法 /
      心跳存活看 `due`」；确认轮次（`NO_PROGRESS_HEARTBEAT_ALIVE`）用尽后交
      `stall_disposition`——先重派、预算用尽才收口；回炉清确认轮次；
      诊断补 `enforce_trigger`/`heartbeat_alive`/`task_heartbeat_age`
- [x] T3 `cleanup.py`：`_pending_self_report_live_seqs` 改用同一判据（心跳存活只在未到期
      时豁免），并透传在飞起点
- [x] T4 测试 `tests/runtime/test_issue_7159_stall_enforcement.py`：长构建下限前不误杀、
      下限后确认轮次→重派、判据时间下限边界、env 钳制、在飞工具不判死、CAS 幂等、
      重派预算用尽收口、关闭态只诊断、事件侧同一判据（含在飞）、三引擎参数化
- [x] T5 回归：`tests/runtime`（含 `#6705` 心跳存活用例按「先重派、预算用尽才收口」对齐）；
      `make lint`
- [x] T6 文档：`docs/issue-7159/{spec,plan,task}.md`（含 #6705 关系的口径说明）
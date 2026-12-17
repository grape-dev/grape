# Task: Issue #7159

- [x] T1 `liveness.py`：新增执法到期判据 `enforcement_due` + `stall_enforce_streak_limit` /
      `enforcement_max_seconds`（单点，任务侧/事件侧共用；`classify_progress` 保持唯一进展判据）
- [x] T2 `scheduler.py`：执法门改为「心跳缺失立即执法 / 心跳存活看判据到期」；
      连续计数落 `errors` 诊断槽（`NO_PROGRESS_STALLED`，就地替换、进度恢复即清），
      回炉时计数归零；重派/收口诊断补 `enforce_trigger`/`stall_streak`/心跳年龄
- [x] T3 `cleanup.py`：`_pending_self_report_live_seqs` 改用同一判据（心跳存活只在未到期时豁免）
- [x] T4 测试 `tests/runtime/test_issue_7159_stall_enforcement.py`：硬上限回收、连续性门槛、
      进展/长推理不误杀、计数清零、引擎绑定保留、CAS 幂等、达上限收口 + 事件同事务收敛、
      事件侧同判据、三引擎参数化
- [x] T5 回归：`tests/runtime` + `tests/insight` + `tests/arch*`；`make lint`
- [x] T6 文档：`docs/issue-7159/{spec,plan,task}.md`（含 #6679 运维处置归属说明）
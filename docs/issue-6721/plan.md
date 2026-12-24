# Issue #6721 — qa 任务按有效进展动态续期

## 目标

让仍在真实推进的长复核 qa 任务不在静态 tier（qa=3600s）被一刀切判死；确实无进展
的任务继续由 no-progress 看门狗收口。

## 范围

- `src/domains/runtime/engine/timeout_policy.py`：qa 节点动作分档、续期模型与封顶。
- `src/domains/runtime/engine/task_activity.py`：最后有效进展时间读取。
- `src/domains/runtime/engine/scheduler.py`：超时巡检按续期截止收口，判死前落快照。
- `src/domains/runtime/agents/failure_info.py`：续期快照随 failure_info 透传。
- `src/domains/runtime/public/__init__.py` + `src/domains/insight`：超时失败口径覆盖
  `timeout_failed` 终态。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 续期驱动 | 最后有效进展锚点 | 心跳不等于进展，每次进展后保留完整静默窗口 |
| 续期额度 | 每次一个静默窗口 | 与 silent_window 同源 |
| 续期上限 | 档位体系最大值（max 档 7200s） | 无上限会掩盖真卡死 |
| 无进展收口 | no-progress 看门狗（600s 级） | 超时巡检只作外层兜底 |
| qa 分档 | 节点动作（review/readback/comment） | 评论类短任务不再占 long 档 |

## 验收

- 持续有进展的 qa 越过 3600s 后按续期上限继续运行；
- 无进展任务由 no-progress 收口；
- failure_info 可查 `last_effective_progress_at` / `completed_nodes` / `renewal_count`；
- 任务级 `AGENT_SILENT_EXTEND_CAP` 覆盖进程级 env；
- coding 7200s 档位不变；
- 现有相关测试与新增回归测试通过。
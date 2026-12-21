# Issue #6975 — 终态回报丢失补偿终态收敛

## 目标

任务终态已落库、事件终态写被 DB 行锁（1205/1213）打断后，后续补偿必须带既有归因
收敛，不再合成无源「原始回报丢失」终态。

## 范围

- `src/domains/runtime/engine/service.py`：`_cascade_event_terminal` 读取事件既有
  `failure_info.phase` 参与补偿文案；`failure_phase` 在任务终态提交后用独立事务写入，
  锁等待失败短退避重试；`converge_event_to_task` 透传既有归因。
- `src/domains/runtime/engine/cascade.py`：`is_sourceless_compensation` 将
  `cascade_converge` 归因与「真·无源回报」分桶。
- `src/kernel/cascade_converge_metrics.py`：新增终态回报结论分桶指标，锁等待失败
  独立为 `lock_conflict` reason、`cascade_failure_phase` stage。

## 验收

- 事件带 `cascade_converge` 时补偿 result 含 `未收敛原因=cascade_converge`，不计入无源补偿。
- 任务终态提交后 `failure_phase` 首写失败可退避重试补齐。
- 终态回报成功率 / 补偿行占比可按 `grape_event_terminal_report_total{outcome}` 查询。
- 现有终态收敛测试通过。
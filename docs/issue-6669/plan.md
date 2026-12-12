# Issue #6669 方案设计

## 方案概述

把终态收敛结论集中到 `cascade.converge_terminal`：按任务终态映射事件终态，决定回填真实结论或合成补偿；合成时透传 `agent_tasks.errors` 与最后已知事件。`service._cascade_event_terminal_impl` 是唯一写入点，现有主路径/补偿入口复用同一 helper。

## 实现路径

1. `cascade.py`
   - `converge_terminal(task_status, prev_event_status, triggered_by, real_result, original_errors)`
     统一返回 `event_status/exit_code/cascade_reason/result/structured_output`。
   - `build_cascade_result` 透传原始错误与最后已知事件；无原始证据时保留
     `CASCADE_NOTICE`（原始回报丢失），有证据时用 `系统补偿` 前缀并附 `原始错误=`。
   - `is_sourceless_compensation` 作为发布校验判据。
2. `service.py`
   - `_cascade_real_result` 在 `result_text` 为空时回填 `task_messages` 最后一条 agent 文本。
   - `_cascade_event_terminal_impl` 统一走 `converge_terminal`；`triggered_by=sweeper`
     且同事件仍有活跃执行行时返回 `CASCADE_SKIPPED`，把收敛让给活跃主控。
   - `audit_sourceless_cascade_compensations` 扫描窗口内全部终态
     （completed/failed/cancelled）的无源合成补偿；指标用窗口存量 Gauge 覆盖写，
     告警按 seq 集合变化只对新命中 seq 打 ERROR。
3. `cleanup.py`：sweeper 事件回收显式传 `TRIGGER_SWEEPER`；事件巡检周期调用发布校验
   （只度量/告警，不并入 cleaned）。
4. `cascade_converge_metrics.py`：新增无源补偿窗口存量 Gauge（可回落）。

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 终态结论生成 | 各路径各自拼 / 统一 helper | 统一 helper | 避免再次漏路径 |
| 无真实结论 | 只写补偿 / 透传原始错误 | 透传原始错误 | 失败计数与排障看到根因 |
| sweeper 补偿 | 无条件合成 / 检查活跃主控 | 检查后让位 | 多主控并发时只让真实收敛方写 |

## 测试

`tests/runtime/test_issue_6669_cascade_full_paths.py` 覆盖四类终态、原始错误透传、
执行流文本回填、sweeper 活跃主控闸门与发布校验。

## 风险

| 风险 | 缓解 |
|------|------|
| 活跃主控判定误伤 | 仅对 `triggered_by=sweeper` 生效；无活跃行时行为不变 |
| 消息回填取到用户文本 | 只取 `actor=agent` 的 `type=text`，老库无 actor 列时降级 |
| 发布校验扫描开销 | 24h 窗口 + 单轮上限，低频事件巡检调用 |
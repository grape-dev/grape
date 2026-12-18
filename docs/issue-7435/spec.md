# Spec — Issue #7435：在途并发巡检剔除系统留痕 + 单条在途超时巡检

来源：Issue #7435 spec 评论（issue agent，可开发性评级 ready、二次判定 go）。本文件是
仓库内的需求基线，冲突时以 Issue 评论为准。

## 目标

同 Issue 同阶段 `running/dispatched` 巡检不再把系统时间线留痕行（`runtime_retry` /
`runtime_stalled` / `runtime_blocked` / `runtime_disposal`）当成独立执行事件；同组的
**两个非轨迹** running 执行事件仍必须告警（不因修误报而漏报）。另立单条在途超时巡检，
覆盖「一条 running 长期不收敛」在噪声里没有出口的盲区。

## In Scope

1. 重叠巡检按 `event_type` 排除留痕类型，类型集合引用 `src/kernel/system_trace_events.py`
   的 `SYSTEM_TRACE_EVENT_TYPES`（不复制字符串）。
2. 审计 marker 携带 `count` / `seqs`，按其去重（同组同形态在窗内不重复刷）。
3. 新增单条在途超时巡检：非轨迹 `running`、`started_at` 超阈（env
   `GRAPE_STALE_RUNNING_SECONDS`，默认 7200s）、且无对应在途任务 → 独立 WARNING
   `A2A_STALE_RUNNING_ALERT` + `event_skipped(event_type='stale_running')` 审计 +
   复用现有清扫器回收路径写终态。
4. 调度循环接入新巡检：异常隔离、单轮有界。
5. 回归/新增单测：轨迹对不误报、非轨迹正例不漏报、单条超时告警并回收、marker 去重。

## Out of Scope

- 不新增/修改 `events` 列（无 `is_trace` / `origin_event_seq` / `trace_kind`），无 schema
  变更与迁移。
- 不改 `src/domains/insight/**`，不改告警通知渠道与前端展示。
- 不改阶段守卫与派发准入语义。
- 不批量回刷历史存量事件。

## 验收标准

- 同组「执行事件 + 轨迹行」或两条轨迹行不再触发 `A2A_CONCURRENT_RUNNING_ALERT`，不写
  `dispatch_overlap` 审计行。
- 同组两条非轨迹 `running/dispatched` 仍触发 WARNING 并写审计（正例回归）。
- 审计 `detail` 含 `count` / `seqs`，窗内同形态重复扫描不增行。
- 非轨迹 `running` 超阈且无活跃任务 → 独立告警 + 审计 + 事件回收为终态；有活跃任务或
  未超阈不误告警/误回收。
- 巡检查询保留 `idx_events_status` 与时间上界，不引入每 tick 全表 GROUP BY。
- 现有测试通过。
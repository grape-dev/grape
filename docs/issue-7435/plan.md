# Issue #7435 实现方案

Spec 见本目录 `spec.md`（定稿于 Issue 评论）；本文只记实现侧决策。

## 落点

- `src/domains/runtime/event_store.py`
  - `_OVERLAP_EXCLUDED_EVENT_TYPES = SYSTEM_TRACE_EVENT_TYPES`：留痕类型单一来源，
    重叠巡检 SQL 加 `event_type NOT IN (...)`；`idx_events_status` 与 `created_at`
    上界不变，过滤只落在结果集投影上，不新增索引也不改表。
  - `detect_concurrent_running_overlaps`：去向重 marker 与 `detail` 用同一串
    `agent=… count=… seqs=…`，即「同组同形态」= 同一 marker；组成员变化（count/seqs
    变）视为新形态，仍留一条审计。
  - `detect_stale_running_events`：单条在途超时巡检。扫描条件
    `status='running' AND started_at 非空 AND started_at < now-threshold AND
    created_at >= lookback AND event_type NOT IN (...)`，`ORDER BY started_at LIMIT`。
  - `stale_running_threshold_seconds`：`GRAPE_STALE_RUNNING_SECONDS` 覆盖默认 7200s，
    下限 300s（防配置成 0/负值把正常在途判死）。
- `src/domains/runtime/engine/cleanup.py`
  - `event_seqs_with_active_tasks(cursor, seqs)`：抽出「仍有在途任务」判定，
    `sweep_stuck_events_once` 与新巡检共用（含 `_pending_self_report_live_seqs`
    的四类时间戳 + 心跳双轨判活），两侧口径不再各自维护。
  - `_recover_dead_events(dead)`：把 `sweep_stuck_events_once` 里「终态级联 → 逐条精收 →
    降级重试 → 末段 bulk → cancel_direct_task」整段抽出，行为逐字保持。
  - `recover_stale_running_events(seqs)`：新巡检的回收入口，直接复用上面同一实现。
- `src/domains/runtime/engine/scheduler.py`：并发巡检调用处同轮接入，独立 try/except
  （失败只告警不阻断调度），`asyncio.to_thread` 执行。

## 边界与取舍

- `started_at` 是 UTC ISO（worker 写入），`created_at` 是存储层墙钟（`db_now_str` 口径）：
  两者绝不混比。`started_at` 缺失的事件留给清扫器「未开始」分支（10min），本巡检不碰。
- 回收不另立状态机：条件 UPDATE 幂等由既有路径保证，回收失败保留 running 下轮重试。
- 去重窗沿用 `GRAPE_OVERLAP_AUDIT_WINDOW_SECONDS`（600s）与 `db_now_str` cutoff，
  MySQL CST 下窗口不被放大。
- 无表结构变更，无迁移。

## 测试 seam

公开接口：`event_store.detect_concurrent_running_overlaps` /
`event_store.detect_stale_running_events`（行为 = 返回值 + `event_skipped` 审计 +
事件终态）。新用例 `tests/runtime/test_issue_7435_stale_running_patrol.py`：
轨迹行不计重叠（含纯轨迹组）、同轮扫描非轨迹正例不漏报、marker 含 `count`/`seqs` 且
窗内不增行、单条超阈无任务 → 告警+审计+回收终态、有活跃任务 / 未超阈不误处理、
阈值走 env。
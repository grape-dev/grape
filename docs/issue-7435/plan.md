# Issue #7435 实现方案

Spec 见本目录 `spec.md`（定稿于 Issue 评论）；本文只记实现侧决策。

## 落点

- `src/domains/runtime/event_store.py`
  - 留痕类型直接引用 `SYSTEM_TRACE_EVENT_TYPES`（不再另起本地别名）：重叠巡检 SQL 加
    `event_type NOT IN (...)`；`idx_events_status` 与 `created_at` 上界不变，过滤只落在
    结果集投影上，不新增索引也不改表。
  - `detect_concurrent_running_overlaps`：去向重 marker 与 `detail` 用同一串
    `agent=… count=… seqs=…`，即「同组同形态」= 同一 marker；组成员变化（count/seqs
    变）视为新形态，仍留一条审计。
  - `detect_stale_running_events`：单条在途超时巡检。扫描条件
    `status='running' AND started_at 非空 AND started_at < now-threshold AND
    created_at >= lookback AND event_type NOT IN (...)`。
    **回看深度与阈值强耦合**：`lookback = max(独立回看窗, 2×阈值)`——已超阈的候选不可能
    在 `now-threshold` 之后创建，回看窗一旦浅于阈值就裁掉全部候选、巡检静默失效。
    审计窗/回看窗各走自有 env（`GRAPE_STALE_RUNNING_AUDIT_WINDOW_SECONDS` /
    `GRAPE_STALE_RUNNING_LOOKBACK_SECONDS`），不沿用 overlap 巡检参数。
  - 候选窗口按 `(started_at, seq)` 升序 keyset 翻页，每页先探活在途任务再翻页：
    活跃过滤是 Python 侧双轨判定进不了 SQL，靠翻页保证「最老一批候选仍持有在途
    任务」不把后面的判死事件饿死在窗口外。单轮取 `scan_limit` 条判死、最多
    `_STALE_RUNNING_SCAN_PAGES` 页候选，探活与回收都在候选查询的锁段之外。
  - 探活读入口走清扫器同一条 `cleanup._sweep_cursor`（自有 DSN 时独立连接，单库
    拓扑短 `db_lock`）：批量 task/心跳查询不得在裸共享主连接上进行。
  - 审计 `elapsed` 对 `started_at` 显式按 UTC 解析（执行侧写 naive UTC，`parse_dt`
    会把 naive 值当 MySQL 墙钟 CST，偏差一个时区）。
  - 去重与回收**解耦**：审计去重只约束 `A2A_STALE_RUNNING_ALERT` 与
    `event_skipped(stale_running)` 写入，回收对**全部**判死事件尝试；回收失败的
    running 事件下一轮即便命中去重也照样重试。
  - 去重 marker 与审计 detail 共用单一构造函数（`_overlap_marker` / `_stale_marker`），
    去重查询走同一个 `_audit_seen`，改动一侧不会与另一侧失配。
  - 重叠组 marker 带**完整** `seqs=[...]`（不再是 `first..last`）：同 count、同首尾、
    成员不同的两组是不同形态，区间写法会把后者去重掉；`]` 收口保证 LIKE 子串不会把
    `[1,2]` 与 `[1,2,3]` 判成同一形态。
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
- 去重窗走本巡检自有的 `GRAPE_STALE_RUNNING_AUDIT_WINDOW_SECONDS`（600s）与
  `db_now_str` cutoff，MySQL CST 下窗口不被放大，且不与 overlap 巡检参数互相牵扯。
- 告警可达性（QA P3）：清扫器每 15min 一轮、按 30min 判据静默回收同一判据的事件，
  故正常运行时本巡检基本不会先于清扫器命中——它是清扫器失效/滞后时的后备告警；
  「仍在途任务」的单条超长在途不在此判死（回收会与仍存活的执行流重复），由
  `stall_observe` 的停滞可观测性留痕与通知覆盖。Issue 定稿 Spec 的验收口径即
  「超阈**且无对应在途任务**才告警」，两者一致，不改判据。
- 无表结构变更，无迁移。

## 测试 seam

公开接口：`event_store.detect_concurrent_running_overlaps` /
`event_store.detect_stale_running_events`（行为 = 返回值 + `event_skipped` 审计 +
事件终态）。新用例 `tests/runtime/test_issue_7435_stale_running_patrol.py`：
轨迹行不计重叠（含纯轨迹组）、同轮扫描非轨迹正例不漏报、marker 含 `count`/完整 `seqs`
且窗内不增行、同 count 同首尾但成员变化算新形态、单条超阈无任务 → 告警+审计+回收终态、
回看窗浅于阈值仍能命中候选、窗内已审计不挡住回收、回收失败保留 running 下一轮不重复
告警（候选仍在，去重断言有牙）、有活跃任务 / 未超阈不误处理、阈值走 env。
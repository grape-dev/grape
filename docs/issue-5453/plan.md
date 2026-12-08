# Issue #5453 · 方案设计

## 单源复用

| 能力 | 单源 |
|------|------|
| completed 未交接判定（10min 确认窗） | `patrol.detect_no_handoff_tasks` |
| 运行中静默判定（默认 600s） | `stall_observe.evaluate_stall` / `sweep_stall_observability` |
| 消息派发（归属人 + 仓库群） | `stall_observe.dispatch_observability_notification` → `notify.notify_issue_event` |
| 卡片 | `notify.build_card`（`kind=stalled/runtime_stalled/runtime_blocked`） |
| 重派入口 | `handoff_guard.event_detail_url` + `retry_idempotency_key`（同轮次幂等） |
| 渠道健康 | `channel_health.ChannelHealthTracker` + outbox 最近 `sent` 记录 |

## 判定

- `patrol.detect_no_handoff_tasks` 产出 finding 时，对候选任务回捞 `result_text`；
  命中疑问启发式（问号结尾 / 请确认 / 请选择 / 需要你 等）→ `reason=question_unanswered`
  并附 `question_text`（≤200 字），否则维持 `no_handoff_evidence`。
- 启发式实现于 `stall_observe.result_looks_like_question`，经 runtime public 透出，patrol 复用。

## 通知路由

- `run_patrol_once` 在落库后对**本轮新** `broken/no_handoff/dispatch_stalled` findings 调
  `notify_patrol_findings` → `dispatch_observability_notification(kind=stalled)`。
- `sweep_stall_observability` 的 `runtime_stalled`、阻塞收口/错误流兜底的 `runtime_blocked`
  同样携带阶段/时长/原因/重派链接。
- 通知随卡片字段（stage/stalled_minutes/reason/question_text/retry_url/event_url）下发；
  纯文本渠道在正文/编号选项降级版里同样可见链接。

## 渠道 MRU + 降级注明

- `outbox.recent_sent_channels(user_id)` 只读最近 `sent` 行（payload.user_id 比对，跨方言）；
  `channel_health.recent_successful_channels` 为对外读口。
- `notify_user` 扇出前按 MRU 稳定排序；发送前用健康态判 paused 安装：
  - 有可用安装 → 可用卡片 note 注明「原渠道 X 不可用（paused），本条已改由 Y 送达」；
  - 全部 paused → note 注明「已排队，恢复后补投」，行保持 pending。
- 既有 `record_degraded_delivery` 行为保留。

## 幂等与恢复

- `notify_user` 新增 `event_key`，进内存去重键与 outbox `out_track_id`；
  stalled 用 `{stage}:{episode}`（episode=`completed_at` 或 `tid:last_effective_at`）。
- 同一停滞期 → 同一键 → 只 1 次；恢复后新 episode（last_at 变化）→ 新键 → 再提醒。

## 不写 failed

停滞只写 `status=running` 时间线与通知，不进入 `fail_task` / 红卡统计。

## 调度接线核实

`sweep_stall_observability` 已由 `scheduler.py:4414` 在 autopilot 巡检中
`asyncio.to_thread` 调用，无需补接线。
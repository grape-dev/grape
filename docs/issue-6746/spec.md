# Spec — Issue #6746：worker 会话串行槽幽灵占位

## 目标
消除 worker 会话串行槽「幽灵占位」：会话标识残留于 `active_sessions` 而 `active_tasks` 已无对应任务时，
该会话新任务被无限「认领 → 立刻退回 → 回炉」，持续占用全局 DB 锁并拖垮无关接口。

## 现状（根因）
1. 槽冲突判定只看「会话标识是否在 `active_sessions`」，不校验占位任务是否仍在在跑账本，
   与同文件代次判定不同源（`src/domains/runtime/engine/agent.py` 认领循环）。
2. 服务端无计数兜底：冲突回炉不累加计数、每次回炉刷新 900s
   `serial_wait_since` 基线，使 watchdog 结构性失效；换引擎重试不生效。
3. 成本放大：`requeue_task` 全量持全局锁，单次 5.26~5.43s。

## 范围（本批 = M1：A 止血 + C 兜底）
- **A（客户端止血）**：槽冲突判定以「与槽绑定的在跑任务」为唯一真源。`active_sessions` 残留
  但无任何 `active_tasks`/`active_task_objs`/`active_run_tokens` 背书的 sid 判为幽灵槽，清槽接管、
  正常开跑；仅当占位者确为另一在跑任务时才退回。
- **C（服务端兜底）**：冲突回炉累加独立的 `session_conflict_retry_count`（与 session_guard 的
  `session_retry_count` 解耦；旧库缺列时从 `errors` 的 `SESSION_SLOT_CONFLICT` 记录续算），
  达阈值（3）判 failed「会话槽异常」；回炉不刷新 900s 基线；池任务按候选引擎集合排除刚拒绝
  该任务的引擎（无候选时降级广播），使换引擎重试生效；冲突回炉不被活跃度守卫静默丢弃。
- 不在本批：B（槽单一真源 + 看门狗遍历槽）、D（`requeue_task` 锁范围收窄）。

## 验收
- 幽灵槽（`active_sessions` 有 sid、在跑账本无对应任务）下新任务正常开跑、不退回。
- 同一任务连续回炉 3 次落 failed，`session_conflict_retry_count` 可见、错误信息为「会话槽异常」。
- 冲突回炉不刷新 900s 基线。
- 回归硬门禁：正常「同会话另一在跑任务 → 新任务排队」行为不变，不得被判幽灵并发双跑。
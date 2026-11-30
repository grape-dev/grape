# Spec（#4742）：chat 空绑定排队收敛 + 入队前可认领判定

基线：weekly-13-ch；实现依据：Spec 评论 204549072。

## 目标（对齐 Issue 验收）

1. chat 入队任务 `queued` 有上界：入队补 `pool_engine_ids` 绑定（source=auto，复用 #253 既有收敛）；同时 `_check_stale_queued_tasks` 新增空绑定 chat 收敛段（覆盖存量空绑定任务），阈值沿用 `HEALTH_STALE_QUEUED_THRESHOLD`（默认 120s），不另设魔法值。
2. send / send/stream 入队前共用与 claim 侧同一把尺子的可认领判据（`engine_health_ok` 唯一真源 + probe + `backend_health.claim_allowed` + 凭据 active，与 `_check_pool_engines_reachable` 引擎级闸门同序列，不判 tag/scope——定向 claim 本就不判）；不可认领不入队，返回可读错误 `error_code=ENGINE_UNCLAIMABLE`（retryable），不返回 `queued:true`。
3. 新增监控计数 `grape_chat_queue_unclaimed_total{outcome=stale_wait|stale_failed}`（kernel/chat_queue_metrics，独立计数器），未认领告警与「环境准备失败（凭据注入）」可区分（errors 前缀 `[chat_unclaimed]` + 独立指标）。

## 判据同源（与 #3635 协调）

- 新公开函数 `service.chat_target_claimable_reason(runtime_id)` 是「入队侧可认领」唯一真源；`_check_stale_queued_tasks` 空绑定 chat 段复用其内部 `_runtime_claimable_reason_locked`，#3635 的 sweep/claim 改造可直接引用同一函数，避免双份逻辑漂移。

## 范围

- `src/domains/runtime/engine/service.py`（判据函数 + sweep 空绑定 chat 段 + fail helper）
- `src/domains/runtime/routes/chat.py`（`_enqueue_chat` 与 `/send/stream` 队列分支：门禁 + pool 绑定）
- `src/kernel/chat_queue_metrics.py`（新增）+ `src/domains/insight/observability/__init__.py`（注册）
- `tests/runtime/test_issue_4742_chat_stale_queued.py`（新增）

范围外：worker 侧 LLM 凭据注入修复（#4754）。

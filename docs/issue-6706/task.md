# Task: Issue #6706 落地拆解

> **敏感信息声明**：本文不含真实 IP、域名、账号、用户 ID、仓库名或 token（一律 `<xxx>` 占位）。

1. `src/domains/runtime/engine/failure_accounting.py`
   - [x] `next_consecutive` / `compute_backoff_seconds` + 默认常量（退避算数唯一实现）
   - [x] `scheduler.py` 两处委托（`_next_consecutive` / `_compute_backoff_next_run`），退避封顶/基数下限引用共享常量
2. `src/domains/runtime/pipeline/card_node_retry.py`
   - [x] `account_from_rows()`：`events` 表同卡片同节点连败折账（异因断链，计数归一委托共享内核）
   - [x] `node_rows_filter()` / `scan_window()`：拦截行与回执行在 SQL 侧排除，窗口随上限伸缩
   - [x] `evaluate()`：放行 / 退避未到 / 熔断
   - [x] `rejection_text()`：拦截回执文案（卡片 + 节点 + 次数 + 原因）
   - [x] 配置读取（`GRAPE_CARD_NODE_RETRY_LIMIT` / `..._BACKOFF_BASE_SECONDS` / `..._BACKOFF_CAP_SECONDS`，带默认值）
3. `src/domains/runtime/pipeline/event_pipeline.py`
   - [x] `_enqueue_pipeline_task` 入口接入 `_card_node_retry_decision`；拒绝即收口返回
   - [x] `_land_card_node_retry_rejection`：回执 + 事件收口（含计数/退避明细）
   - [x] 熔断真实卡片先恢复 failed 再落 `awaiting_input`（收口之后再落不可迁移）
   - [x] `_schedule_card_node_backoff_retry` / `_run_card_node_backoff_retry`：退避未到排到点重派，
     重放前校验是否已被更晚的同节点事件取代
   - [x] 人工重开入口 `_dispatch_pr_subscription_redispatch` 传 `card_retry_bypass=True`
4. `src/domains/runtime/pr_merged_sre_retry.py`
   - [x] `claim_for_redispatch` 提升为公开抢占口径（清掉上次失败的结果与诊断），供延迟重派共用
5. `tests/runtime/test_issue_6706_card_node_retry.py`
   - [x] 计数累加 / 成功复位 / 异因断链
   - [x] 退避序列与窗口
   - [x] 熔断触发与上限可配置
   - [x] 窗口不被拦截行撑满、窗口随上限伸缩
   - [x] 漏斗集成（不建任务 + 收口字段）
   - [x] 退避排到点重派、取代校验、熔断真实卡片落 `awaiting_input`
6. 验收
   - [x] `python3 -m pytest tests/runtime/test_issue_6706_card_node_retry.py` → 19 passed
   - [x] 派发链路回归（#528 / #5978 / #5999 / #6227 / #4088 / #496 / #4486 / #3790 / #3800 / #6146）与基线同结果
   - [x] 自审查 5 轴 + 开源前置增量检查
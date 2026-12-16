# Task: Issue #6706 落地拆解

1. `src/domains/runtime/engine/failure_accounting.py`
   - [x] `next_consecutive` / `compute_backoff_seconds` / `compute_backoff_until` + 默认常量
   - [x] `scheduler.py` 两处委托（`_next_consecutive` / `_compute_backoff_next_run`），删除重复实现
2. `src/domains/runtime/pipeline/card_node_retry.py`
   - [x] `account_from_rows()`：`events` 表同卡片同节点连败折账（自回吐排除、回执行不参与、异因断链）
   - [x] `evaluate()`：放行 / 退避延迟 / 熔断三态
   - [x] `rejection_text()`：拦截回执文案（卡片 + 节点 + 次数 + 原因）
   - [x] 配置读取（`GRAPE_CARD_NODE_RETRY_LIMIT` / `..._BACKOFF_BASE_SECONDS` / `..._BACKOFF_CAP_SECONDS`，带默认值）
3. `src/domains/runtime/pipeline/event_pipeline.py`
   - [x] `_enqueue_pipeline_task` 入口接入 `_card_node_retry_gate`；拒绝即收口返回
   - [x] `_land_card_node_retry_rejection`：事件收口（含计数/退避明细）+ 回执 + 真实卡片 `awaiting_input`
   - [x] 人工重开入口 `_dispatch_pr_subscription_redispatch` 传 `card_retry_bypass=True`
4. `tests/runtime/test_issue_6706_card_node_retry.py`
   - [x] 计数累加 / 成功复位 / 异因断链
   - [x] 退避序列与窗口
   - [x] 熔断触发与上限可配置
   - [x] 自回吐排除
   - [x] 漏斗集成（不建任务 + 收口字段）
5. 验收
   - [x] `python3 -m pytest tests/runtime/test_issue_6706_card_node_retry.py` → 21 passed
   - [x] #6694 用例（`test_issue_6694_normal_failure_accounting.py`）不回归 → 5 passed
   - [x] 派发链路回归（#528 / #5978 / #5999 / #6227 / #4088 / #3800 / #6146 / #3744 / s75）与基线同结果
   - [x] 自审查 5 轴 + 开源前置增量检查
# Plan: Issue #5068

## 单一来源

- 分类与重试收口沿用 `src/domains/runtime/engine/transient_retry.py`（#403 判定层），
  不新增第二套分类器；#4949 复用同一 `error_class` 口径。
- 失败原因结构沿用 `src/domains/runtime/agents/failure_info.py`，只新增字段，不改既有
  schema 必填项，旧事件读取不受影响。

## 分类

`TRANSIENT_PATTERNS` 增加带网络语义的完整短语（下列与正则实际行为一致）：

- `network error|failure|exception|unreachable|reset|timeout|timed out|down`
- `task_start failed after N retr(y|ies)`（worker 模型流启动失败原文）
- `upstream unavailable|disconnected|flush error|timed out|timeout|connection (reset|refused|closed|failed|dropped)`
- `request|response|upload|download` 近邻瞬时动作 `aborted|interrupted|terminated|timeout|reset|refused|disconnected`（**不含 `failed`**，避免「upload failed: quota exceeded」等业务/永久失败被误判可重试）
- `stream error|aborted|closed|interrupted|terminated|flush error|unexpectedly`

永久错误（401 鉴权、`Model not found`、配额耗尽、`validation error` / `invalid payload` /
`not found` 等明确永久原因）先于瞬时特征判定，确保不被误重试。

## 退避与预算

- 新增 `retry_max_delay()` / `retry_budget()` 读取 `GRAPE_TRANSIENT_RETRY_MAX_DELAY` /
  `GRAPE_TRANSIENT_RETRY_BUDGET`。
- `_backoff_delay` = `min(base × 2^n, max_delay)`。
- `_planned_retry_wait_budget` 按指数序列累计，超过预算即不再安排 requeue，
  写 `TRANSIENT_RETRY_EXHAUSTED`（含 `budget_exhausted`）。
- 退避使用既有 `threading.Timer` + `_do_requeue`：任务保持 `running`，到期原子回
  `queued`，不写终态、不 ProcessKilled。

## 结构化失败原因

- `failure_hints(error_class)` → `retryable` / `suggested_action` / `action_label`。
- `failure_info.build/parse/finalize` 透传新增字段；`failure_info_for_exit` 支持显式
  `error_class`，否则按文案推断。
- `fail_task` / `complete_task` / `direct_executor` 收尾把重试记录里的 `error_class`
  传给失败归因，保证 result 摘要与结构化字段同口径。

## 前端

- `EventView.failReasonText`：`fi.retryable === true` → 「重新派发」引导 + 按钮文案；
  `=== false` → 需人工介入提示；字段缺失（旧事件）不追加提示，保持原文案。
- zh/en `events.json` 与视图 `DEFAULTS` 同步新增文案键。

## 测试

- `tests/runtime/test_issue_5068_upstream_transient.py`：网络抖动分类、永久错误反例、
  指数退避可配置、预算耗尽结构化原因、fail_task 落库、failure_info 降级。
- `tests/js/test_issue_5068_failure_retryable.js`：前端可重试引导与旧事件降级源码级断言。
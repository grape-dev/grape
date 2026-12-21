# Issue #6849 方案设计

## 根因

418 是**内容型**拦截，与 413 的**体量型**拦截不是一回事。现有降级把两者放进同一条
「拆批重发」路径：413 拆批能把超大消息隔离出来，418 拆批只会让每一半继续命中同一
条规则，最终把整批内容变成一条 `dropped` 占位——真正的信息（哪一步、为什么被拦）
在拆批过程中被丢掉了。

## 设计

### 1. 错误语义分层（`engine/client.py`）

- 新增 `WafBlockedError(ReportBatchError)`：`status` 恒为 418，附 `headers`（白名单
  响应头）与 `text`（响应体摘要）。继承 `ReportBatchError`，历史 `except` 分支与
  测试语义不变。
- `_request._record` 增加可选 `headers`：仅 418 时提取 `server` / `via` /
  `x-request-id` / `x-waf-*` 白名单键并截断，避免任意响应头撑大落库行。
- `report_messages` 在 `400 <= status < 500` 统一抛错之前先判 418 → `WafBlockedError`。

### 2. 上报降级分层（`engine/message_report.py`）

- `degrade_failed_batch` 首判 `isinstance(err, WafBlockedError)`：**不进**
  `split_resend`，直接走专用降级。
- `build_waf_blocked_placeholder(batch, err, minimal=False)`：
  ```
  {"blocked": true, "error_kind": "environment_blocked", "status": 418,
   "count": N, "reason": "cloudwaf 418", "hint": "server=...; x-request-id=...",
   "types": {"tool_use": 3, "text": 1}, "affected_steps": ["...", "tool:bash"],
   "data_len": 1234, "first_type": "tool_use"}
  ```
  **不含原始内容**（`data_head` 换成 `data_len`），这是只读降级的落点：内容留在
  worker 日志，平台侧只记录「什么内容被拦、拦了多少、影响哪一步」。
- 送入补报队列：418 **不入队**。补报重放同一内容必然再次 418，入队等于制造无限
  重放；把「可重放」留给 413 的体量型失败。
- 占位发送若再次 418/抛错 → 退到 `minimal=True` 占位（只含 status/count/
  error_kind），保证阻断事实必达，不因占位失败退回静默。
- 返回增加 `blocked` 计数与 `error_kind`，`dropped` 对 418 恒为 0。

### 3. 环境阻断统计与告警

- 新增 `src/kernel/waf_blocked_metrics.py`：
  `grape_waf_blocked_total{status,source}` + `record_waf_blocked()`（未安装时 no-op，
  worker 包不带 prometheus_client 也能 import）。
- `src/domains/insight/observability/__init__.py` 启动时 `install(registry)`。
- 主控 `service.report_messages` 落库前识别环境阻断占位（`type=log` 且
  `error_kind=environment_blocked`）→ `record_waf_blocked(source="messages")`。
  计数点放在落库路径上：worker 侧指标是 no-op，主控 `/metrics` 才是可抓取面。
- `deploy/alerts.yml` 新增 `GrapeWafBlockedBurst`：5 分钟内 > 0 次即 `warning`，
  说明里关联 worker 日志与规则核对动作。

### 4. 不改的部分

- `split_resend` / `build_dropped_placeholder` / 413、400 路径保持原语义。
- 任务终态判定不改：一次只读日志被拦不升级为任务失败，但阻断事实进 task_messages
  与指标，任务的「完成充分」不再依赖这条缺失日志来掩盖。
- CloudWAF 规则属环境配置，不在本仓修改。

## 兼容与降级

- `WafBlockedError` 是 `ReportBatchError` 子类：任何未更新的 `except ReportBatchError`
  仍按批次级失败处理，不会让上报主流程抛出新异常类型。
- `build_waf_blocked_placeholder` 的失败路径有两级兜底，任一级失败只落 WARNING，
  不影响后续消息上报与任务收尾。

## 测试

`tests/runtime/test_issue_6849_waf_418.py`：

1. `report_messages` 418 → `WafBlockedError`（且 `isinstance(., ReportBatchError)`），
   413 仍抛 `ReportBatchError`（区分）。
2. `degrade_failed_batch(418)`：`report` 只被调用一次（不拆批）、占位含 `status=418`、
   `blocked=true`、`dropped` 缺失、`affected_steps`/`types` 有值、无补报入队。
3. `degrade_failed_batch(413)` 对照：发生拆批（多次调用），仍产出 `dropped` 占位，
   失败消息入队。
4. 占位首次发送 418 → 退到最小占位并送达。
5. `_flush_report_batch` 418 → `"ok"`，占位已送达、补报队列为空。
6. `worker_report_queue` 重放 418 → 出队，不无限重放。
7. 主控 `service.report_messages` 识别占位并计数（指标 uninstalled 时 no-op 也验证）。

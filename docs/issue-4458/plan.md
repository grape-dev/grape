# Issue #4458 实现方案

## C 组（先行）

- `src/api/exception_handlers.py`：`exception_log_fields()` 输出 `exc_type / exc_repr /
  exc_stack`（截断）；全局 handler 日志四项齐全，`request_id` 缺失时复用头/生成并回写
  `X-Request-ID`。
- `src/domains/runtime/webhook_inbox.py::record_webhook_failure()`：独立短连接、
  全局锁外更新 `last_error`（截断 2000）+`attempts+1`，失败吞掉。
- `src/domains/runtime/routes/webhook.py`：`/webhook/gitcode` 包一层 try/except，
  未处理异常先落 inbox 记录再抛给全局 handler；仓删/enqueue 失败两条 500 同样落库。

## A 组

- 新增 `src/kernel/service_lifecycle.py`：`boot_id()`、`startup_attrs()`、
  `record_request()`、`emit_exit(reason)`（once + 优先级）、`install_lifecycle()`。
- 启动序列 `src/api/contracts_wiring.py::bind_all` 追加 `boot_id`；
  event lifespan 启动 `mark_service`/退出 `emit_exit("lifespan_shutdown")`；
  `apps/runtime/webhook/main.py` 安装钩子并加宽 graceful shutdown。
- 请求中间件写 `record_request`；退出记录带 `db_lock_metrics.last_hold_snapshot()`。

## B 组

- `db_lock_metrics`：`background_owner(job, slot)`、`owner_kind()`、`last_hold_snapshot()`、
  超预算 `owner_kind` + 栈采样（`DB_LOCK_HOLD_MAX_LOG_DEDUP_S` 限流、截断）、
  `segmented_hold()` / `run_in_segments()`。
- `webhook_inbox`：purge 改按 500 行分段 `select→delete`，段间释放锁；
  inbox loop 的 `asyncio.to_thread` 调用包 `background_owner`，持有者从
  `bg:asyncio_9` 变为 `bg:webhook_inbox_purge#N` 等。
- `deploy/alerts.yml` / `deploy/loki-rules.yml`：bg 慢持有、webhook 5xx、启动/退出配对缺失。

## 风险

- 信号注册不接管退出：handler 只记录并链式调用前一个 handler。
- 分段 purge 保留原有幂等语义（select→delete 按 id），失败可下轮重跑。
- last_error 写失败只 debug，不改变响应码与 `consumed` 终态。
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

## PR #2328 审查返工（Required）

- **R1 启动计数（A 组）**：`record_start` / `emit_exit` 按 `boot_id` 只计一次
  （`_START_BOOT` / `_EXIT_BOOT` 守卫），同一 boot 重复触达不再写第二条日志、
  不再自增；`install_metrics` 新建 Counter 时用 `_TOTALS` 累计值重放一次，
  解决「入口 install_lifecycle 早于 observability 注册」的补计需求而不重复计数。
  验收：`mark_service` + `record_start` 重复调用后 start=1、exit=1。
- **R2 配对告警（A 组）**：`increase(start[1h]) > increase(exit[1h])` 对「仍在运行」
  的进程天然成立 → 长期误报。改 boot 维度判定：启动时读跨 boot 标记
  （`GRAPE_LIFECYCLE_STATE_DIR`，默认 `data/.lifecycle`，原子写、写失败静默降级），
  只对「同一 service、pid 已消失、clean_exit=false」的上一个 boot 计一次
  `grape_service_lifecycle_unpaired_boots_total{service}` 并落
  `service_lifecycle: unpaired_previous_boot previous_boot_id=... boot_id=...`；
  运行中 / 已干净退出 / 并发同类实例都不计入。`deploy/alerts.yml` 与
  `deploy/loki-rules.yml` 改为该正向信号，不再比较 start/exit 增量或行数。
- **R3 webhook 500（C 组）**：`record_webhook_failure` 由 UPDATE 改 upsert——
  插入 `status=orphan_5xx` 占位行（不可被 claim）并 `ON CONFLICT(repo_key,
  delivery_id)` 更新 `last_error`/`attempts+1`，让 enqueue 失败（已 rollback）
  与仓删失败（不入队）两条路径一定落得下现场；`enqueue_webhook` 命中占位行时
  升级为 pending（不把上游重投吞成 duplicate）；占位行按 dead 同口径 7 天归档。
  两条 500 分支复用 `exception_handlers.log_api_error` 落四项 ERROR
  （`API error (/webhook/gitcode): exc_type=... exc_repr=... request_id=...` + 截断栈），
  响应带 `X-Request-ID`，外层未处理异常仍只由全局处理器打一条 ERROR（不重复）。
- **R4 测试**：补计数平衡、运行中/已死 boot 判定、占位行 upsert 与升级、
  两条 500 的日志与落库用例；修复 B 组分段 purge 引入的
  `test_purge_only_touches_consumed_and_dead` 回归（假 DB 无 `fetchall` → 改真实
  sqlite，断言 consumed/dead/超期 pending/占位行四类清扫与归档）。
## PR #2336 QA 复审（第三轮 Required：容器 PID 1 配对告警）

- **R5（A 组）**：`deploy/docker-compose.yml` 与 `deploy/hosted/entrypoint.sh`
  直接 `exec` 起 uvicorn，容器内应用即 PID 1，重启后 pid 不变。旧口径
  `key=service@pid` + `_pid_alive(pid==os.getpid())` 直返存活，使上一 boot 标记
  永被判「自己仍在跑」，既不计数又被覆盖，`GrapeServiceExitPairingMissing`
  在 SIGKILL/OOM/容器重建下失效。
  修法：
  1. key 纳入实例身份 `service@instance@pid`（`GRAPE_INSTANCE_ID` >
     `HOSTNAME`/`gethostname`），多副本各自 PID 1 时 key 唯一；
  2. 同 key 不同 `boot_id` → 上一 boot 已结束（boot_id 每进程唯一），不再
     `os.kill` 判自己；
  3. 同实例才用 `os.kill` 判活；跨实例（跨 pid 命名空间）只用 staleness
     有界回收，不越权互判为孤儿；
  4. 状态 read-modify-write 用 `fcntl.flock` 串行化，写失败首条 warning；
  5. 存活条目不按 7 天 aging 淘汰。
  验收：预置 `{pid: os.getpid(), boot_id:"prev", clean_exit:false}` 计数=1；
  同容器 kill -9 后重启落 `unpaired_previous_boot`；多副本互不计数。

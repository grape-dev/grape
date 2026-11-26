# Plan: Issue #4442 — 实现方案

## 模块设计（全部落在 `src/domains/runtime/routes/events.py`，不新增模块）

### 新增 emit 调度器 `_emit_redispatch_plugin_event(bus, event, *, seq, task_id, repo_key, issue_id, agent_type)`

三条路径**互斥**（协程只创建一次、只交给一个 loop，保证「恰好 emit 一次」）：

| 条件 | 路径 | 说明 |
|------|------|------|
| `asyncio.get_running_loop()` 成功 | `loop.create_task(bus.emit(event))` | 已有 loop 上下文，不阻塞调用方 |
| `RuntimeError` 且 `_plugin_main_loop()` 有值 | `asyncio.run_coroutine_threadsafe(coro, main_loop)` | 线程池线程的标准做法；**不新建 loop**，避免把 loop 亲和的 listener 带到别的循环 |
| 都拿不到 | `asyncio.run(coro)` | 本线程新建 loop；同步可断言（`_shared/no listeners` 场景安全） |

- 异步路径（Task / concurrent.futures.Future）统一挂 `add_done_callback(_reap)`：协程自身异常
  不会回到调用栈（否则只剩 `Task exception was never retrieved`），在此打点 `reason=emit_error`。
- 禁止 `get_event_loop()`（全分支移除；源级 AST 守卫看护）。

### 主 loop 引用的取法

- `_capture_plugin_main_loop()`：在本模块异步端点（`a2a_redo_event` / `submit_conversation`）
  入口记下 `get_running_loop()`；`_PLUGIN_MAIN_LOOP` 为进程内单引用，loop 变了才覆盖。
- `bot_manager.loop`：历史部署兜底（weekly-11 起引擎模式已退役 legacy BotManager，通常为
  `None`）。
- 两者都不可用 → `asyncio.run`（见上表）。解析前校验 `is_running()` / `is_closed()`，不复用死 loop。

### 失败可观测

- `PIPELINE_EVENT_EMIT_FAIL_METRIC = "grape_pipeline_event_emit_fail_total"`，标签 `reason`
  ∈ `no_running_loop`（无可用 loop / 建任务失败）/ `emit_error`（emit 协程抛异常）。
- `_ensure_emit_fail_counter()` **幂等**取/建计数器：同一 registry 内同名 Counter 重复注册抛
  `DuplicateTimeseries`，历史教训见 `runtime.py` `_relay_total` 注释（句柄被置 None → 指标只剩
  HELP/TYPE 无样本）。重复执行本模块（tests 逐用例清 `sys.modules`）时复用 registry 在册实例。
- WARNING 统一带 `seq / task_id / repo_key / issue_id / agent_type`（缺失值 `-`）+ `reason=`，
  保留既有 `[redispatch] plugin event emit failed` 前缀，Loki 既有查询口径继续命中。
- 语义：失败不重试、不回滚，重派回执维持既有成功语义（事件是编排通知，非事务关键路径）。

## 测试方案（`tests/runtime/test_4442_plugin_event_emit.py`，7 例）

| 用例 | 断言 |
|------|------|
| `test_thread_without_loop_emits_exactly_once` | `threading.Thread`（名为 AnyIO worker thread、无 running loop）+ plugin=True 走真实 `redispatch_event` → emit 1 次、事件字段正确、无 `plugin event emit failed` |
| `test_running_loop_emits_exactly_once` | create_task 路径 emit 1 次，且落在调用方 loop（不新建 loop） |
| `test_no_loop_thread_delivers_to_captured_main_loop` | 主 loop 在另一线程 `run_forever`、重派在线程池线程 → `run_coroutine_threadsafe` 投递，emit 1 次且落在主 loop |
| `test_emit_exception_warns_with_fields_and_counts` | emit 抛异常 → 1 条 WARNING 含五字段 + `reason=emit_error`、指标 +1、`no_running_loop` 不串味、回执仍 `redispatched` |
| `test_async_emit_failure_is_reaped` | create_task 路径异常经 done 回调落 WARNING + 指标 +1（不漏报） |
| `test_capture_and_resolve_main_loop` | 异步端点捕获 loop；loop 关闭后解析为 None（回退 asyncio.run） |
| `test_events_route_has_no_get_event_loop` | AST 源级守卫：模块内无 `get_event_loop` 调用，有 `get_running_loop` |

夹具：内存 sqlite（含 `agent_tasks.pool_selector`）+ 直接钉 `ev._rt_db`（`_DomainDbProxy` 在测试
环境会走 `uses_own_dsn` 连真库）；`_bus` 用最小替身记录事件与执行 loop。

## 风险与缓解

| 风险 | 缓解 |
|------|------|
| `asyncio.run` 被用于已有 loop 上下文 → RuntimeError | 严格按 `get_running_loop()` 成败分支，三条路径各有单测 |
| 主 loop 引用缺失 → 落到新建 loop | 只影响 in-process listener 的 loop 亲和性；本仓无 `pipeline/node/requeued` 订阅者，且失败仍可观测 |
| 指标重复注册静默失联 | `_ensure_emit_fail_counter()` 幂等 + 注册失败留 WARNING |
| 与 #4302 同源问题被误认为已修 | 修复点边界写在 spec/PR 描述，验收以本文件路径为准 |
| 告警接入 | 指标名与 `reason` 口径固定，sre 侧补 Grafana 规则（本单不做） |

## 门禁

- `python3 -m pytest tests/runtime/test_4442_plugin_event_emit.py -q`
- `make lint`、`python3 scripts/check-arch.py`
- 新增用例接入 `.github/workflows/lint.yml`（本仓惯例：新回归套件必须有 CI 入口）
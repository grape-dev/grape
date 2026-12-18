# Plan: Issue #7535 — GSB → insight 事件通道可用性与可观测性

## 1. 候选表治理（`src/kernel/gsb/client.py`）

- 本地回退候选的启用条件从「无条件追加」改为「无 env/注册表候选，或本机端口 TCP 探测可达」——
  已配置的候选即使全被摘除也不算「无候选」，不可达的回退不会重新进入轮转。
  探测结果按 TTL 缓存（`_FALLBACK_PROBE`，TTL 同 `GRAPE_GSB_CANDIDATE_TTL`），避免每个请求都建连接。
- 新增进程级候选健康表 `_CANDIDATE_DOWN`（值 = 摘除到期时刻 + 末次连接期错误类型）：传输期连接错误
  （`ConnectError` / `ConnectTimeout`）的候选立即登记摘除，TTL 内不再进入轮转；TTL 到期先 TCP 探测，
  不可达则续期，可达才放回。表挂在模块级——`RemoteProvider` 每次调用都会新建 `GsbClient`，
  实例级状态记不住。
- 单进程 legacy 语义保留：没有任何 env/注册表候选时回退地址照常使用，不做探测。

## 2. 超时预算 + 服务级熔断（`_request`）

- `deadline = now + min(总预算, per-method 超时)`；每次尝试 `timeout = min(单候选上限, 剩余预算)`。
  总预算默认 10s（`GRAPE_GSB_TOTAL_BUDGET`），单候选上限默认 2.5s（`GRAPE_GSB_CANDIDATE_TIMEOUT`）。
- `with_timeout()` 语义不变：仍按线程本地覆盖本次调用的总时长，只是优先生效的是更小的那个值。
- 服务级熔断（模块级，按 service 名）：连续传输失败达阈值（`GRAPE_GSB_BREAKER_THRESHOLD`，默认 5）
  打开，冷却期（`GRAPE_GSB_BREAKER_COOLDOWN`，默认 30s）内快速失败——抛出与末次失败同类型的异常，
  保持 provider 的 `GsbRemoteTimeoutError` / `GsbRemoteUnreachableError` 映射与指标标签语义；
  冷却后只放一个半开试探，成功闭合、失败重新打开。半开试探权在调用的每个出口结算：
  没发出请求（候选全被摘除）或抛非传输异常时交还试探权并重新冷却，不让 `probe` 卡在 True。
  `GRAPE_GSB_BREAKER=off` 可关闭。
- 非幂等写的既有语义不变：连接期失败才换候选，读相位超时计写歧义并原样抛出。

## 3. 事件级日志

候选全失败时输出一条 `GSB candidates exhausted: service=... method=... path=... candidates=[url:Err, ...]
suppressed=[url:原因, ...]`：试过的候选与被摘除的候选连同各自原因落在同一条里，
替代逐候选多条 WARNING 再靠人工还原。一次尝试都没有（候选都在摘除期内）时落
`GSB candidates suppressed: ... candidates=[url:原因, ...]`。

## 4. 自检可观测（`selftest.py` / `metrics.py` / `server_common.py` / `deploy/alerts.yml`）

- `metrics.py` 新增 `gsb_selftest_failures_total{service,method}`（Counter）与
  `gsb_selftest_consecutive_failures{service}`（Gauge）。
- `selftest.py` 在 `run_selftest_once()` 内落指标与进程内状态（最近结果、最近成功时间、连续失败轮数），
  暴露 `selftest_snapshot()`；`gsb_selftest_loop` 沿用 `asyncio.to_thread` 执行。
- `attach_health` 的 `/health` 增加 `gsb_selftest` 字段，只暴露不改 liveness 200；
  `GRAPE_GSB_SELFTEST_STRICT_READY` 打开时，自检模块判定的连续失败让 `/readyz` 判 not_ready（默认关闭）。
- `deploy/alerts.yml` 新增规则：`gsb_selftest_failing == 1`（阈值只在自检模块定义一处）。

## 5. insight 侧背压

- `routes/internal.py` 全部改为同步 `def`：FastAPI 把同步路由放进线程池执行，同步 DB 调用因此
  离开事件循环。这是框架对这一场景的标准机制，不引入第二个执行器。
- `observability/rollup.py::snapshot_runtimes` 把每行的时间解析与在线判定移到锁外，
  锁内只保留 INSERT 与清理。
- `observability/alerts.py::_repo_metrics` 把各聚合查询结果在锁内取齐，仓库维度的累加移到锁外；
  执行期间仍只持 `db_lock`，不新增锁，不反向取 `event_lock` / `owner_lock`。

## 测试 seam

- 客户端：seam 是 `GsbClient._http.request`（既有测试已用 FakeHTTP 替换），断言候选清单、请求次数、
  每次 attempts 的 `timeout`、总耗时与异常类型。
- 自检：seam 是 `selftest.get_service`（既有测试已替换）与 `/metrics` registry。
- 告警规则：seam 是 `deploy/alerts.yml` 文件本身（既有用例已按规则文件断言）。
- insight：seam 是路由函数的协程性（结构性守卫）。
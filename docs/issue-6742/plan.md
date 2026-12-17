# Plan: Issue #6742 — GSB 事件读超时风暴：无 failover / 无计数 / 无归因

## 根因（落点修正）

窗口内失败的四类调用（`agent-sessions/row`、`events/status-counts`、`events/search`、
`events/seq-page`）都是**用 POST 承载的只读 RPC**（查询参数走 body），不是写入。
GSB 客户端把 POST 一律当作非幂等写，读超时后既不切换候选、也不计数，只落一条 WARNING。
调用方（rollup 读侧）拿不到结果即回退 live，表现为 rollup stale。详见 `root-cause.md`。

## 改动设计

### 1. 传输层（`src/kernel/gsb/client.py`）

- `_request()` / `post()` 增加 `idempotent` 参数：
  - `idempotent=True`：调用方声明本次请求无副作用（POST 承载的读 RPC），读超时/协议错可
    逐个候选重放；
  - 其余非幂等写读超时 = 结果不可判定：计写歧义、在异常上挂回读对账线索
    （`gsb_write_ambiguous / gsb_path / gsb_instance / gsb_method / gsb_write_ambiguous_at`），
    然后原样抛出。
- 连接期失败仍按原语义对任何方法切换候选。

不引入幂等键重放：`X-Idempotency-Key` 在服务端没有消费方（仓库既有头是 `Idempotency-Key`，
内部写路由不读），「服务端按键去重后同键重放安全」不成立。保留一个无消费方的键只会
制造错误的安全假设，因此删除该参数，写歧义统一走「回读对账」而非「盲重放」。

### 2. 指标（`src/kernel/gsb/metrics.py`）

- 新增 `gsb_write_ambiguous_total{service,path,gsb_instance,err,method}`，与既有
  `remote_timeout` 状态标签分开；`observe()` 不动，避免既有面板口径分裂。
- 进程内维护写歧义**时间线**，`write_ambiguous_snapshot(window_seconds)` 按窗口统计总量
  与命中实例数。Prometheus Counter 是累计值，不能直接当窗口量——那会让规则越过阈值后
  永久 firing，也让 stale 归因永久停在 `event_write_failure`。
- 实例标签命名为 `gsb_instance`（不用 Prometheus 保留标签 `instance`），否则默认
  `honor_labels:false` 下会被 scrape 目标重命名为 `exported_instance`，按实例分组的
  brownout 规则会分组到抓取目标。

### 3. 读 RPC 声明幂等（`src/domains/contracts/remote/{http_client,runtime_remote}.py`）

- `ServiceHttpClient.post()` 透传 `idempotent`。
- `RuntimeServiceRemote` 里所有用 POST 承载的只读 RPC（事件读、任务读、统计读）标
  `idempotent=True`。这是本窗口风暴的直接修复：读超时后切换候选而不是直接抛。
  超出 Spec「事件台账三接口 + agent-sessions/row」的部分同属只读 RPC，标记幂等是同一
  类修复且无副作用，一并覆盖，避免同一风暴在其它读端点上复发。

### 4. 状态终态保护（`src/domains/runtime/event_store.py`）

- `events/status-counts` 是**读侧聚合**，没有独立写表，不存在需要 CAS 的「版本写」。
  状态权威写入的终态保护（后到的旧终态被拒绝）已由既有 `update_event_status` 提供，
  本 PR 不改它，也不另起版本列。

### 5. 观测归因（`src/domains/insight/observability/overview.py`、`alerts.py`）

- `/api/obs/overview` 回退 live 时携带 `stale_reason`：近 600s 有写歧义 →
  `event_write_failure`，否则 `rollup_lag`；可见仓库为空不标 stale。
- 平台指标 `gsb_write_ambiguous`（窗口总量）与 `gsb_write_ambiguous_instances`（窗口内
  出现实例数）；种子告警规则 `gsb_write_ambiguous_repeat`（>10/10min）与
  `gsb_write_ambiguous_brownout`（≥2 实例），并在 `deploy/alerts.yml` 提供同名规则。

落点修正后，四个只读 POST 的读超时不再计写歧义，会正常切换候选；若仍回退 live，归因
落到 `rollup_lag`——它准确描述「读路径延迟导致 rollup 读侧滞后」。`event_write_failure`
只为真正的非幂等写歧义保留，不再被读超时污染。

## 与 Spec 的偏差（显式声明）

- **AC1 幂等键/重放/三态对账**：Spec 以「48 次非幂等写失败」为前提，但根因复核证明
  48 次全是 POST 承载的**读**，没有写失败。故不实现服务端幂等键去重与三态对账
  （无真实写路径可挂，属投机代码）；读超时靠 `idempotent=True` 确定性切换候选收敛，
  非幂等写歧义通过回读线索 + 窗口计数暴露。请确认接受该修正。
- **AC6 `status-counts` 版本 CAS**：`status-counts` 是只读聚合，不存在写入版本；终态
  CAS 已由 `update_event_status` 提供且本 PR 未改动。请确认接受该口径。
- **AC3/AC4 跨进程**：写歧义计数是进程内时间线。四进程拓扑下 GSB 客户端在 mgmt、
  告警/归因在 insight，应用内读数仍为 0；该拓扑依赖 `deploy/alerts.yml` 的 Prometheus
  规则（`increase(gsb_write_ambiguous_total[10m])`）完成告警。跨进程的应用内归因需把
  写歧义落为可查询事件，属后续单，本实现不虚构跨进程计数。

## 任务拆解

1. 传输层 `idempotent` 声明、读超时切换候选、写歧义计数与回读线索；
2. 指标 `gsb_write_ambiguous_total` + 窗口快照；
3. 读 RPC 标 `idempotent=True`；
4. 总览 stale 归因 + 告警规则；
5. 单测：只读 POST 读超时切换候选、写歧义计数与回读线索、窗口快照（滑出窗口归零）、
   与 `remote_timeout` 隔离、overview 真实出口的 stale 归因与空 scope。
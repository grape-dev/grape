# Issue #7754 / PR #4478 待定数值登记（B2 `<undecided>` 清单）

本文件是 B2 规则要求的**可追溯登记面**：下列数值目前只由「默认值 + env 可配」承载，
**默认值尚未通过五源闸门**（a 明确业务要求 / b 标准或厂商文档 / c 项目内既有同口径常量 /
d 实测数据 / e 四源未命中）。e 类一律以 `<undecided: 需要何种测量>` 占位，测量完成后再固化。

来源写法：`a/b/c` 类已可追溯（下表保留来源说明）；`e` 类为占位，不得当作来源。

| 数值 / env | 当前默认 | 缺什么测量 | 测量方法 | 负责 |
|---|---|---|---|---|
| `WORKER_HEARTBEAT_SEC` | 120s | 生产 Worker 心跳间隔分布（失联判定误报率） | 采样生产 Worker 心跳到达间隔 ≥24h，取 p95/p99；与失联告警误报率联合定档 | 待指派（平台/运维） |
| `WORKER_LEASE_HEARTBEAT_MULTIPLIER` | 5 | 租约=心跳倍数的失联恢复时距 | 心跳丢失后到租约回收的时距分布；按 5× 与 3× 对照误回收/双执行率 | 待指派（平台/运维） |
| `CLAIM_LEASE_MIN_SEC / CLAIM_LEASE_MAX_SEC` | 30 / 3600 | 单次 claim 租约窗口与批量 claim 压测 | 批量 claim（limit 1..100）下 job 执行时长分布；取 p99 作为上限依据 | 待指派（平台/运维） |
| `WORKER_JOB_RETRY_BACKOFF_SEC` | 5,15,60,300 | 失败后重试成功所需间隔分布 | 按 job_type 统计失败→成功的间隔分布（p50/p95），据此定档退避序列 | 待指派（平台/运维） |
| `WORKER_JOB_RETRY_BACKOFF_CAP_SEC` | 600 | 退避封顶需 ≥ 序列末档的实测依据 | 同上；校验封顶不截平末档并观察恢复时延 | 待指派（平台/运维） |
| `WORKER_JOB_MAX_ATTEMPTS_MAX` | 20 | job 行重试上限的失败率/耗时分布 | 按 job_type 统计连续失败重试曲线，确定上限是否应低于 20 | 待指派（平台/运维） |
| `ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC` | 8s | 公网 LLM/端点建连 + 首字节耗时分布 | 管理台「测试连接」实测 ≥100 次，按 provider/region 分档取 p95 | 待指派（平台/运维） |
| `ENDPOINT_GUARD_MAX_TIMEOUT_SEC` | 10s | 公网端点请求长尾耗时 | 同上样本的 p99 与超时失败率对照 | 待指派（平台/运维） |
| `SANDBOX_ORIGIN_BACKFILL_BATCH` | 500 | 大表分批 UPDATE 的锁持有时间与总耗时 | 在影子库按 100/500/1000 批量执行，对比锁等待与总耗时 | 待指派（平台/运维） |
| `WORKER_SCAN_TIMEOUT_SEC` | 120s | 首扫端到端耗时 p95（按平台/模板数分档） | ≥50 次真实扫描，按平台与模板数量分档记录 p95/p99 | 待指派（平台/运维） |
| `WORKER_KILL_TIMEOUT_SEC` | 120s | kill 端到端耗时 p95 | ≥50 次真实 kill（含平台 API 往返）记录 p95/p99 | 待指派（平台/运维） |
| `SCAN_JOB_TIMEOUT_SEC / SCAN_JOB_TIMEOUT_FLOOR` | 600s / 60s | 整轮扫描耗时与回收地板关系 | 整轮扫描耗时分布；地板不得高于健康作业最短耗时 | 待指派（平台/运维） |
| `SYSTEM_LLM_CONNECT_TIMEOUT_SEC` | 8s | 按 provider/region 的建连 + 首 token 延迟分布 | ≥100 次「测试连接」实测，按 provider/region 分档取 p95 | 待指派（平台/运维） |
| `BACKGROUND_MAX_TRACKED` | 256 | 后台任务并发峰值 | 生产高峰后台任务并发数（spawn_background 采样）峰值与 p99 | 待指派（平台/运维） |
| `TEMPLATE_JOB_LOOKUP_LIMIT` | 500 | 模板数分布与页签轮询窗口 | 各 Provider 模板数量分布 + 轮询周期内新增 job 数，验证 500 覆盖最近一轮 | 待指派（平台/运维） |
| `TEMPLATE_DELETE_CHUNK` | 500 | 分块大小对批量删除耗时的影响 | 按 100/500/900 分块对照删除 1k/10k 模板的耗时与锁持有时间 | 待指派（平台/运维） |
| `SCAN_WAIT_BACKOFF_FIRST_SEC / SCAN_WAIT_BACKOFF_MAX_SEC` | 0.2 / 1.6 | Worker 回执 p95 与 DB 轮询成本 | 回执时延分布 × 轮询频次成本，取不放大 DB 压力的退避 | 待指派（平台/运维） |
| `PROBE_PROVIDER_MAX_CONCURRENCY` | 2 | 平台侧探活并发与 429 误伤率 | Provider 级并发探活压测：并发 1/2/4 下的成功率与 429 比例 | 待指派（平台/运维） |
| `WORKER_SYNC_REPLY_WAIT_SEC` | 5s（下限 0；admin 内部入口显式 0） | Worker 回执 p95 与前端可接受空白时长 | 5s 是「settings 已发布契约成功路径必须返回真实结果」的业务下界（a 类）；<undecided: 需回执 p95 实测> 后才能调小/调大。admin scan/kill 显式 0 = 入队即返回（A4/<200ms，a 类） | 待指派（平台/运维） |
| `CLOUD_SANDBOX_DESYNC_GRACE_S` | 120s | 收尾两跳（杀箱→killed→complete）间隔 p95 | 生产收尾链路时距分布 | 待指派（平台/运维） |
| `DEVBOX_MINT_LOCK_TTL_SEC / DEVBOX_MINT_LOCK_WAIT_SEC` | 180s / 45s | 签发端到端耗时与竞争等待分布 | 含回收旧凭据的签发耗时分布 + 并发签发排队分布 | 待指派（平台/运维） |
| `PROBE_EVENT_RETENTION_DAYS / SCAN_JOB_RETENTION_DAYS` | 30 天（来源 a：§10.22.7） | 台账行增长速率/月与可回溯天数 | 来源为明确业务要求，仅需实测校验存储增长是否可承受 | 待指派（平台/运维） |
| `WORKER_MAINTENANCE_PURGE_INTERVAL_SEC` | 3600s（来源 a：§10.22.7 同一 1h 节流） | 清理耗时与台账增速 | 来源为设计文档 §10.22.7；实测清理单轮耗时即可 | 待指派（平台/运维） |

> 约定：测量完成前不得声称该值「已定档」；`docs/design/global-workers.md` §10.22.13
> 的同名行保持 `<undecided>` 状态，两者同步更新。

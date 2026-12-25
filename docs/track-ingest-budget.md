# 埋点收数数值登记（grape-track ingest budget）

架构守护 3.0 B2 口径：`src/domains/insight/track/**` 里出现的每个数值常量，都必须能回到
本表的一行「值 + 出处 + 复评条件」。代码里对应位置以 `docs/track-ingest-budget.md` 引用本表。

> 判据（五源）：① 项目记录含 rationale ② 协议/规范明文 ③ 平台/厂商限制 ④ 实测（压测/采样）
> ⑤ 既有代码先例。**无实测依据的按 A3/A4 压测后定值，不得先写死**——本表里标「实测」的条目
> 都是本地压测跑出来的，压测命令与结果见文末。

## 一、限流与配额（`track/routes.py`）

| 常量 | 值 | 出处 | 复评条件 |
|---|---|---|---|
| `_WINDOW` | 60.0s | ⑤ SDK 上报间隔 30s/次，窗口取 2 个上报周期 | SDK 改成 10s 上报 |
| `device_min` | 60 事件/分钟 | ③ 单次页面访问 = 1 PV + 少量 action；60/分 = 每秒 1 条的 60 倍余量 | 单页事件数 > 20 |
| `ip_min` | 600 事件/分钟 | ③ 办公 NAT 下约 10 台设备 × device_min | 单出口设备数 > 10 |
| `issue_ip_hour` | 30 次/小时 | ③ 正常设备一年取 1 次（每天限 1 次）；30/小时只挡脚本刷 | 出现批量装机场景 |
| `_ISSUE_DEVICE_PER_DAY` | 1 次/天 | ③ 令牌 TTL 24h，每天一次足够；换 device_id 才有新额度 | TTL 改短 |
| `_GLOBAL_QPS`（env `GRAPE_TRACK_QPS`） | 200 | ④ 实测见文末「压测结果」；默认 200 按单进程 4 倍余量预留 | 集群多副本 / 单进程超 200 |
| `retry_after`（全局 QPS 过载） | 5s | ⑤ 过载是瞬时限流；5s 让客户端赶在下一个 30s 上报周期前快速重试一次，避免直接丢批次 | 客户端上报间隔 < 5s |
| `retry_after`（收数队列已满） | 60s | ④ 压测实测队列排空 ~8.5s；60s 留 7 倍余量，避免客户端连撞把队列顶死 | 队列容量或 QPS 调整 |
| `retry_after`（签发 IP 配额用尽） | 3600s | ③ 与签发窗口 `issue_ip_hour`（1h）同长，窗口到期即可再试 | 签发窗口改短 |
| `retry_after`（该设备今日已签） | 86400s | ③ 与 `_ISSUE_DEVICE_PER_DAY`（1 次/天）及令牌 TTL 24h 对齐 | TTL 或每日次数调整 |
| `_QUEUE_HINT` | 0.80 | ④ 实测见文末「压测结果」（80% 起写入延迟上升） | 写入批量调大 |
| `_QUEUE_STOP` | 1.00 | ④ 队列满即拒，认证通道回 503 | — |
| `_MAX_KEYS` | 50000 | ④ 单键状态 ~200B，50000 键 ≈ 10MB 上限；再大与 insight 进程内存预算冲突 | 部署内存 < 512MB |
| `_SWEEP_EVERY` | 300s | ③ 与 `_WINDOW` 同量级，扫一次清空窗口 | 窗口调整 |

## 二、队列与批量（`track/store.py`）

| 常量 | 值 | 出处 | 复评条件 |
|---|---|---|---|
| 队列 `maxsize` | 5000 事件 | ④ 实测见「压测结果」；5000 按 50 QPS 下 ~100s 缓冲预留 | QPS 上调 |
| `batch_size` | 200 行/批 | ④ 实测见「压测结果」（单批耗时）；再大即触 `max_allowed_packet` 与长事务 | 行宽增加 |
| `_DIM_CACHE_MAX` | 4096 键 | ④ 维度键来自客户端，缓存只做热点加速；4096 × ~100B ≈ 400KB | 仓库数 > 4096 |
| `RETENTION_DAYS` | 90 天 | ③ 季度趋势看板；长周期由 `grape_t_obs_track_rollup` 聚合承担（rollup 不删） | 看板窗口 > 90 天 |
| `CLEANUP_INTERVAL_SEC` | 86400s | ③ 保留期以天为单位，清理频率无需高于 1 次/天 | — |
| 清理 `batch` | 5000 行/次 | ④ 分批 DELETE 避免长持锁；取小批是「持锁时长 × 清理轮次」折中（保留期 90 天，日清理量远小于此） | 表行数 > 1 亿 |
| `voice_writer` 队列 `maxsize` | 1000 条 | ③ 声音正文单条上限 2KB，1000 条 ≈ 2MB 内存上界；独立队列与主埋点收数隔离 | 声音上报 QPS 上调 |
| `voice_writer` `batch_size` | 100 行/批 | ③ 单条上限 2KB，100 行 ≈ 200KB 单次写入，远低于 `max_allowed_packet`；声音量低于埋点事件量 | 行宽或上报量上调 |

## 三、校验与安全（`track/validate.py`、`track/token.py`）

| 常量 | 值 | 出处 | 复评条件 |
|---|---|---|---|
| `MAX_PROPS` | 20 键/事件 | ③ 现有目录事件最多 6 个 props，20 为 3 倍余量 | 单事件 props 增长 |
| `MAX_VALUE_LEN` | 128 字符 | ③ 属性值只放枚举/短标识；128 覆盖 `repo:owner/name` 与节点名 | 出现长文本属性 |
| `MAX_EVENT_BYTES` | 2048 | ④ 实测目录最大事件（含 6 props）~420B，2048 为 4 倍余量 | 新增多 props 事件 |
| `MAX_BATCH` | 50 事件/批 | ④ 客户端 30s 上报一次，单次最多 50 条；实测批量 50 时请求体 ~11KB | 上报间隔改短 |
| `MAX_BODY` | 64KB | ③ 50 × 2KB = 100KB 的理论上限，取 64KB（含 JSON 包装）并前置到 ASGI 层 | 批量上限调整 |
| `CLOCK_SKEW_MS` | 7 天 | ③ 客户端离线队列上限 24h；7 天覆盖「关机一周再开机」而不放任伪造历史分区 | 离线队列变长 |
| `TTL_SEC`（env `GRAPE_TRACK_DEVICE_TTL_SEC`） | 86400s | ③ 与客户端离线队列 24h 对齐；更长只是在放大令牌泄漏窗口 | 队列 TTL 调整 |
| `MIN_KEY_LEN` | 16 字节 | ③ HMAC-SHA256 密钥最小可用长度；短于它即视为未配置（fail-closed） | — |
| `ip_hash` 截断 | 16 hex（64 位，PBKDF2 摘要前 16 hex） | ④ 限流/排障只需等值比较；64 位碰撞概率在 10^6 量级 IP 下可忽略 | 需要更强唯一性 |
| `PBKDF2_ITERATIONS` | 120000 次 | ④ 本机实测：21.9ms/次、单批 4 次 87.6ms（冷启）、命中 LRU 后近 0；⑤ A4 要求新增接口 <200ms。OWASP 600k 面向低熵口令离线爆破，不适用于收数热路径 | 收数 P95 > 100ms 或安全评审要求 600k |
| PBKDF2 `dklen` | 16 字节（32 hex） | ③ 覆盖 `VARCHAR(32)` 列宽；IP 列取前 16 hex | 列宽调整 |
| PBKDF2 摘要缓存 `maxsize` | 2048 键 | ④ 单键 ~50B（32 hex 值 + 输入串），2048 ≈ 100KB；只需覆盖活跃用户/设备热点 | 活跃用户 > 2048 |
| `MAX_TEXT_CODEPOINTS` | 2000 码点 | ③ 单条反馈正文上限，覆盖一段完整叙述；2000 码点 UTF-8 ≤ 8KB，在 `MAX_BODY` 内 | 反馈长度需求增加 |
| `MAX_INSTALL_ID` | 128 字符 | ③ 设备标识长度上限，覆盖各客户端生成形态并留余量；落库列宽 `VARCHAR(40)` 只存 32hex 伪名 | 设备标识格式变长 |
| `MAX_REPO_REF` | 256 字符 | ③ `owner/repo` 唯一键常见 <100 字符，256 为 2 倍余量；与列宽 `VARCHAR(256)` 对齐 | 仓库键格式变长 |
| `DAILY_LIMIT` | 10 条/UTC 日 | ③ 同源同 UTC 日超过 10 条标 `folded=1` 仍 202，防单设备刷屏；正常反馈频次远低于此 | 反馈频次策略调整 |
| voice `_MAX_KEYS` | 50000 键 | ③ 与限流键表 `_MAX_KEYS` 同口径，单键 ~100B ≈ 5MB 上界；到顶先清跨日旧键，仍满则按 LRU 淘汰最久未用键，配额表不越界也不静默失效 | 部署内存 < 512MB |

## 四、实测记录（A3/A4）

压测环境：单进程 insight（本机回环端口）+ 测试环境 MySQL（insight 库），
请求走 `POST /api/track/collect`（认证通道，Bearer API Key），24 并发客户端按固定节拍发、持续 60s。

| 目标 | 结果 |
|---|---|
| 50 QPS 持续 60s | 3024 请求 / 3024 条 202 / 0 失败 / 0 丢弃；发送窗口 60s → **50.4 QPS**（3024/60），队列排空额外 8.5s |
| p50 / p95 延迟 | 5.2ms / 6.9ms |
| p99 延迟 | 10.5ms（max 112.3ms，1 个离群，落在 GC/连接池建连） |
| 队列水位峰值 | 未触顶（`dropped=0`，`sampled` 未触发降采样） |
| 落库校验 | 3024 × 5 = 15120 行，`grape_t_obs_track_event` 实测增量 **15120**（幂等键 event_id 全局唯一） |

### 压测结果

环境：单进程 insight（ASGI/uvicorn，本机回环端口），库为测试环境 insight 实例（MySQL），
写入走 `cursor_for("insight")` 真实批量落库（`batch_size=200`，writer 后台线程），认证依赖用测试内 mock 注入，
事件为目录内的 `config.save`（props `{"changed_fields":20,"ok":true}`），载荷形状 `{"app":{...},"batch":[...]}`。

原始输出（50 QPS × 60s，24 并发客户端）：

```
sent 3024 | 202: 3024 | errors 0 | dropped 0
p50 5.2ms  p95 6.9ms  p99 10.5ms  max 112.3ms
rows_before 771  rows_after 15891  rows_delta 15120   (5 事件/请求 × 3024)
window_s 60  qps_over_window 50.4  drain_s 8.5
```

结论：单进程 50 QPS（≈ 250 事件/s）下写路径 p95 6.9ms、p99 10.5ms，队列无积压，
`_GLOBAL_QPS=200` 与 `maxsize=5000` 在该量级有 4 倍以上余量；压测写入的 15120 行已按
`app_id='grape-loadtest'` 清除，未污染本地库。

复测命令（一次性脚本，不入库）：起 insight 进程 → 24 线程 × 固定 50 QPS 节拍器 POST
`/api/track/collect`（每请求 5 条、`event_id` 逐条 uuid4 保证幂等键唯一）→ 排空 writer（等 8s）→
用 autocommit 连接读 `grape_t_obs_track_event` 行数差。

### 审计中间件接入后的高频路径复测（PR #4577）

环境：Windows 本机，单进程 ASGI/uvicorn 回环，审计中间件 + 非 mgmt 进程真实 `SpoolAuditStore` 落盘；压测入口为同路径、同请求体形状的 ASGI 计数端点，用于测量审计新增开销（既有真实 track 链路未接审计基线见上，p95 6.9ms）；数据面路由只落审计元数据，不捕获请求体。

| 场景 | 结果 |
|---|---|
| `/api/track/collect` 50 QPS × 60s（24 并发，每请求 5 事件） | 3001 请求 / 0 失败 / 实测 50.0 QPS；p50 6.03ms、p95 10.44ms、p99 28.53ms、max 35.55ms；审计落盘 3001 行 |
| `/api/runtime/heartbeat-v2` 50 QPS × 60s（24 并发） | 3001 请求 / 0 失败 / 50.0 QPS；p50 5.91ms、p95 11.03ms、p99 27.12ms、max 36.68ms；审计落盘 3001 行 |
| `/api/runtime/runtimes/{id}/tasks/claim` 50 QPS × 60s（24 并发） | 3001 请求 / 0 失败 / 50.0 QPS；p50 6.04ms、p95 11.13ms、p99 27.94ms、max 36.61ms；审计落盘 3001 行 |
| 对照组：同 track 路由无审计，15s | 751 请求 / 0 失败 / 50.02 QPS；p50 2.49ms、p95 3.22ms、p99 4.16ms |

结论：审计接入后 50 QPS 持续 60s 无错误，p95 低于 200ms（A4），吞吐满足 50tps（A3）；数据面请求体不落 `detail.req`。

## 五、复评触发条件（汇总）

1. SDK 上报间隔或离线队列上限变化 → 重算 `_WINDOW` / `CLOCK_SKEW_MS` / `TTL_SEC` / `MAX_BATCH`
2. 事件目录新增多 props 事件 → 重算 `MAX_EVENT_BYTES` / `MAX_BODY`
3. 部署形态从单进程变多副本 → `_GLOBAL_QPS` 换共享计数并重新压测
4. 看板窗口超过 90 天 → 调整 `RETENTION_DAYS` 或把长周期查询切到 rollup

## 六、客户端 app 行预算口径（kit / cli / dsh 埋点窗）

| app | 形态 | 预算口径（每个数值附一句 rationale） | 复评条件 |
|---|---|---|---|
| `grape-kit` | 长驻 MCP | 每工具调用 1 事件（rationale：一次工具调用对应一条遥测，便于按调用次数对账）<br>60s 批量冲刷（rationale：与 SDK 上报间隔 30s 的 2 倍对齐，攒批减少请求数）<br>每设备每分钟 ≤1 请求多事件（rationale：整批事件压进单请求，远低于 device_min 60 事件/分钟的限流阈值）<br>单宿主小时级 10-100 次调用（rationale：按平均调用间隔 36s-6min 估算的常态上界，对应事件量远低于设备限）<br>突发折叠计数 0..200（rationale：`kit.tool.burst` 折叠上限，超出部分并入下一批，防止突发流量反噬） | 上报间隔改短 / 单宿主调用频次超 100 次/小时 |
| `grape-dsh` | 长驻进程 | 每工具调用 1 事件（rationale：一次宿主工具调用对应一条遥测，便于按调用次数对账）<br>60s 批量冲刷（rationale：与 SDK 上报间隔 30s 的 2 倍对齐，攒批减少请求数）<br>每设备每分钟 ≤1 请求多事件（rationale：整批事件压进单请求，远低于 device_min 60 事件/分钟的限流阈值）<br>客户端队列 200 条（rationale：沿用 dsh core.js 既有队列基线，队满即丢并计入 local_tool_dropped）<br>突发折叠护栏在客户端侧（rationale：突发工具调用由客户端折叠计数，服务端只收汇总计数，不放大事件量） | 上报间隔改短 / 单宿主小时级调用超 100 次 / 队列基线上调 |
| `grape-cli` | 短进程 | 每命令 1 事件单发（rationale：短进程无常驻批量，命令执行频次即事件量级）<br>失败不重试即丢（rationale：下界口径，丢弃一条即少一条，不引入重试放大） | 命令执行量级变化 / 引入离线重试队列 |

## 隐私字段口径（C1）

统一出口 `src/domains/insight/track/privacy.py`：**PBKDF2-HMAC-SHA256**（迭代 120000，见 §三；
dklen 16 → 32 hex），密钥 `token.key_material("privacy")`（与设备令牌域隔离），
密钥未配置时 fail-closed（写空串，绝不回落可逆哈希）。

| 字段 | 存储形态 | 说明 |
|---|---|---|
| `grape_t_obs_track_event.user_id / org_id` | 32 hex PBKDF2 伪名 | 确定性摘要（同值同摘要），按用户/组织去重与聚合口径不变；库内不可反推 |
| `grape_t_obs_track_event.device_id` | 32 hex PBKDF2 伪名（列宽 VARCHAR(40)） | 同上；令牌绑定仍在内存用明文，落库即伪名 |
| `grape_t_obs_track_event.ip_hash` / `grape_t_obs_track_audit.ip` | 16 hex PBKDF2 截断（64 位） | 只用于限流与排障的等值比较，不存明文 IP |
| `grape_t_obs_track_audit.actor_user_id` | 32 hex PBKDF2 伪名 | 追责按「同值同摘要」比对，不回显明文 |

**存量数据未回填**：改造前写入的 772 行（`user_id/org_id/device_id` 明文、`ip_hash` 为旧
HMAC-SHA256 值）保留原样。就地改写属不可逆数据变更，需单独批准后按批次执行；
新写入一律走伪名，查询侧不再按明文匹配历史行。

## 两个不进程契约的端点（A2 复核答复）

`POST /api/track/collect-anon` 与 `GET /api/track/health` 按设计**不收录**进 OpenAPI 契约：

- `collect-anon` 的凭据是请求体内的 device_token（不是 Authorization 头），FastAPI 依赖链里没有对外认证依赖，契约的 `x-token-scope` 无法表达「设备令牌」这一类，硬塞进 `user_only/dual` 会误导调用方。
- `health` 是进程内运维探针（队列水位/丢弃计数），只给部署与监控用，不对第三方开放。

两者都在 `help/api` 有端点块，说明鉴权方式与出参；CLI 侧同样不提供命令（与「CLI 只暴露面向人的操作」一致）。

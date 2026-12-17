# LLM Broker 数据面契约 v1（阶段 1 冻结候选）

> 版本：v1（2026-12-05 起草，2026-12-16 t1 修订：中转 URL 改 `t1/{task_id}` 制式，真实上游不再进 URL）。本文档是数据面（Python embedded / Python 独立进程 / Rust 二进制）的**唯一实现依据**——三种实现对本契约给出逐字节相同的响应即视为「同一契约」。修订需同步三实现+回归用例。
>
> 实现锚点：`src/domains/runtime/routes/llm_proxy.py`（embedded 现实现）、`token.py`（票据）、`llm_broker.py`（URL 映射）；契约回归：`tests/runtime/test_llm_broker_contract_blackbox.py`（目标 base_url 经 `GRAPE_BROKER_UNDER_TEST` 注入，三实现同一套用例）。

## 0. 数据面五动词

```
verify(tk_) → route(task_id) → inject(key) → stream(双向) → meter(task_id)
```

- 数据面对**一个上游 LLM 请求**的完整处理：验票→解析路由→注入真实 key→流式转发→计量上报。
- 数据面**不持 DB 连接**（embedded 形态例外，见 §6）。

## 1. 传输与路由

| 项 | 契约 |
|---|---|
| 监听路径 | `POST /api/llm-proxy/t1/{task_id}/{path}`（t1=URL 制式版本级，与票面 tkh1 同代语义；path 为请求尾部如 `chat/completions`） |
| 其他方法 | POST/GET 透传（POST 主转发链 + GET 轮询/健康检查类）；实现必须不 405 意外路径 |
| 路径 task_id | URL 段只是**定位键**：必须与票面 task_id 一致，不一致 → `403` `{"detail":"path task_id does not match ticket"}`。真实上游域名/base_path **不进 URL**（路由权威在凭据解析，§4） |
| 入口 | 反代（nginx `/api/llm-proxy/` → upstream）。数据面感知 `Host` 头但**不依赖它路由**——路由只认票+凭据 |

## 2. 上游白名单（常量，随部署修订）

```
opengw.clouddeveloper.club, api.deepseek.com, api.openai.com, api.anthropic.com
```

版本演进预留：白名单由控制面下发（阶段 1 起配置项，embedded 读服务端 env，external 读控制面推送）。数据面不查 DB 获取白名单。

## 3. 票据（ticket）

### 3.1 格式

```
tkh1.<b64u(task_id)>.<b64u(backend_name)>.<exp_epoch>.<hmac_sha256_hex>
```

- `b64u` = URL-safe base64，无 `=` 填充，UTF-8
- 签名消息 = `f"tkh1|{task_id}|{backend_name}|{exp}"`（UTF-8 字节）
- 密钥 = `SHA256("llm-token:" + keyring_kid + keyring_key)` 派生（embedded 默认）；`GRAPE_LLM_TOKEN_SECRET`（env，跨进程共享时必须显式配置）优先
- `exp_epoch` = 秒级 Unix；签发时 `exp = now + RUNTIME_TASK_TIMEOUT + 300`

### 3.2 验证算法（verify）

按序，首个失败即拒：

1. 按字面拆分：5 段、首段 == `tkh1`，否则 `TOKEN_INVALID`
2. b64u 解码 task_id/backend_name，`exp` 整数解析，失败 `TOKEN_INVALID`
3. `now > exp` → `TOKEN_EXPIRED`
4. `HMAC(secret, msg) == sig`（恒时比较）→ 不等 `TOKEN_INVALID`
5. 失效名单查（`grape_t_llm_broker_revocations`，主键 `llm-broker-revocations:<task_id>`）：
   名单有行 → `TOKEN_REVOKED_OR_UNKNOWN`。票行（旧判据）已停写——**不得**按「无票行=吊销」实现，
   否则全部票被误判失效。

错误类别（HTTP 映射）：

| 错误 | HTTP | body |
|---|---|---|
| TOKEN_INVALID / EXPIRED / REVOKED / MISMATCH | 401 | `{"detail":"<原因字符串>"}` |
| 缺 token（无 Bearer/x-api-key） | 401 | `{"detail":"missing bearer token"}` |

承载头：`Authorization: Bearer <tk_>` **或** `x-api-key: <tk_>`（anthropic 引擎形态）。二者并存时 Bearer 优先。

### 3.3 密钥轮换语义

keyring 轮换使在途票据全失效（可接受——票据 TTL ≤ 任务时长+5min）。external/Rust 形态必须显式配 `GRAPE_LLM_TOKEN_SECRET`，轮换不在数据面路径上。

## 4. 路由与注入（route + inject）

1. **路由权威在凭据**：验票解出 task_id（并与 URL 段核验）→ 控制面（或 embedded 的 DB 查询）得该 task 的 `_LLM_BASE_URL`——**上游目标 = 凭据 base_url + 请求尾部 path**（真实 url 不进沙箱的制式根基：签票侧生成的中转 URL 只含 task_id）。凭据 base_url 为空 → 视为 `https://api.openai.com/v1`。
2. **凭据域白名单**：凭据 base_url 的 hostname 必须命中 §2 白名单，未命中 → `403` `{"detail":"domain {domain} not allowed"}`（防控制面/DB 被塞入非 LLM 域，把真实 key 发往任意 host）。
3. **凭据不可用**（task 无凭据/组装失败）→ `502` `{"detail":"<原因>"}`。
4. **注入**：重组上游请求——
   - 目标 `<凭据 base_url>/{path}`（保留原 query；base_url 自带 `/v1` 等前缀段）
   - 头白名单透传：`content-type`, `accept`, `anthropic-version`（**仅此三个**；其余丢弃）
   - `Authorization: Bearer <真实key>`（控制面提供；anthropic 上游形态同键——上游协议由真实凭据决定，数据面不加判别）
   - 强制 `accept-encoding: identity`（禁上游 gzip，防转发流被压缩破坏 SSE 语义）
   - 请求体原样（含 `stream:true` 等，数据面不解析）

## 5. 流式转发（stream）

- 上游请求 `send(stream=True)`；**禁重定向**（`follow_redirects=false`，白名单域名 3xx 也可能是绕行）
- 响应头透传：`content-type`、`cache-control`、`retry-after`（如有）；**不透传**上游 hop-by-hop 头
- 响应体：**逐 chunk 即转发，禁缓冲、禁攒包**（embedded 现实现：`aiter_raw` 直写；nginx 前置层 `proxy_buffering off` 是部署侧配套契约）
- 上游错误（4xx/5xx）：状态码与 JSON 体原样透传（含上游错误文案）
- 超时语义：连接 `10s`；**读空闲 `300s`**（`GRAPE_LLM_PROXY_IDLE_TIMEOUT`）；写 `60s`；**无总超时**（长流合法）
- 并发：每数据面实例 `GRAPE_LLM_PROXY_MAX_CONCURRENT`（默认 50）条并发流上限，超出 → `429` `{"detail":"llm proxy concurrency limit"}`（fast-fail，不排队——排队会吃 fd）

## 6. 形态差异表（同一契约的三个实现位）

| 动词 | embedded（grape 进程内） | external Python（第五进程） | Rust |
|---|---|---|---|
| verify 1-4 段 | 同算法 | 同算法 | 同算法（hmac crate；**密钥派生必须与 §3.1 字节一致**——测试向量见 §8） |
| verify 5 段（吊销） | 失效名单表查（本地库；票行停写） | 控制面 resolve 顺带判名单（缓存 TTL 内延迟有界） | 同 external |
| route 凭据 | DB 查 task→llm_cred（`_resolve_task_llm`） | 控制面 resolve 拉取：数据面持一次性 ctrl 票（见 §7.2 票格式）向 `/resolve` 拉取 task→上游+key，TTL 缓存（吊销/凭据变更延迟有界） | 同 external |
| meter | 审计日志（阶段 1 落 llm_usage 表） | usage 采样上报回控制面 | 同 external |
| 白名单 | 服务端 env 常量 | 控制面推送 | 同 external |

## 7. 计量（meter）

**恒定原则**：事实源永远在 grape（obs_llm_usage 按 task_id）；数据面只采样上报，不落库、不双写、不自己算钱；上报失败只记日志，绝不影响转发/任务终态（观测数据非关键路径）。

### 7.1 角色分工：补位不替代

引擎侧已有的用量链（引擎账本 → 任务终态上报 → insight 落 obs_llm_usage）继续承担 **token 明细**（input/output/cache_read/cache_write/reasoning/cost）。数据面 meter 只报**网络事实**——这些字段引擎侧永远拿不到（数据面纯透传不解析请求体，见 §9）：

| 维度 | 引擎行（source=hermes 等） | broker 行（source=llm_broker） |
|---|---|---|
| token 数 | ✅ | ❌（不解析体） |
| model/provider | ✅ | ❌ |
| 实际转发上游域 domain（凭据解析所得，非 URL 路径段） | ❌ | ✅ |
| 上游状态码 status | ❌ | ✅（401/429/5xx 是计费/健康信号） |
| 上游首字节耗时 upstream_ms | ❌ | ✅ |
| 流字节数 stream_bytes | ❌ | ✅ |
| 客户端中断 client_aborted | ❌ | ✅（半途而废的流——引擎侧会缺这条 usage） |

两行同表幂共存（dedup_key=`{task_id}:b{node}:{seq}`，broker 侧 seq 按请求序排；
`node` 为数据面节点标识——`GRAPE_BROKER_NODE` env，缺省回落 `<mode>@<hostname>`，
且**恒带进程实例尾段 `@b<启动时刻>`**（seq 是进程内计数、重启归 1，无实例段的同
task 同 node 行会跨重启撞键互相覆盖）。实例段同时隔离 embedded 与 external 两
进程的 seq 空间；node 为空的事件按旧键 `{task_id}:b{seq}` 幂等）。

### 7.2 上报接口（v1 定稿，2026-12-06）

**控制面收口端点**（external/Rust 数据面用）：

```
POST /api/runtime/llm-broker/usage
Authorization: Bearer ctr1.<task_id>.<exp>.<nonce>.<hmac>   # 与 /resolve 同款一次性控制面票（5 段，见 llm_broker_control.issue/verify_ctrl_ticket）
Content-Type: application/json

{"task_id": "<归属任务>", "events": [UsageEvent...]}
```

**UsageEvent v1 字段**：`task_id`（票面归因锚）/ `seq` / `node`（数据面节点标识，见 §7.1 dedup 键）/ `domain`（凭据解析的上游域）/ `method` / `status` / `upstream_ms` / `stream_bytes` / `client_aborted` / `ts`（ISO8601）。
**明确不收**：token 数、cost、model（归引擎行；bytes→token 估算留给 insight 聚合层并标注估算口径）。

**数据面行为**：
- 批量攒批：满批（`GRAPE_LLM_BROKER_USAGE_BATCH`，默认 20 条）或 5s 定时即 flush；投递线程为 daemon，**进程退出不保证尾批投递**（未满批的尾批丢弃，退出路径无观测计数）；
- 投递失败即**丢弃并计数**（`grape_llm_proxy_meter_dropped_total`）——观测数据不配无界内存、不重排、不退避重试（重试会让重启后的批与新批撞 seq 空间）；
- **embedded 形态**：不经 HTTP——进程内经 insight 的 public 跨域面调 `record_broker_usage`（仓内 runtime→insight 跨域调用的既定姿势；三库分主机部署时 worker 进程需配 insight 域 DSN）。两档最终落库同一条路径，传输形态差异在 §6 形态差异表既定范围。

**落库**：obs_llm_usage 增列（domain/status/upstream_ms/stream_bytes/client_aborted，引擎行为 NULL）+ `source=llm_broker`；加列走正规 migration。v1 只落数据不含对账告警；v2（insight 聚合层）启用对账——引擎漏报检测（broker 有行而引擎无行）、流量归因、429/401 分布看板。

### 7.3 实施分期

| 期 | 内容 |
|---|---|
| v1（本节定稿即实施） | 控制面 /usage 端点 + 数据面批量上报 + obs_llm_usage 加列迁移 |
| v2 | insight 聚合对账告警 + bytes→token 估算口径 |
| 阶段 2 | Rust 数据面对 7.2 接口负责（同契约其余部分） |

## 8. 测试向量（密钥派生一致性）

```
secret = "test-vector-secret"
task_id = "t_vec", backend = "hermes:vec", exp = 4102444800
msg  = "tkh1|t_vec|hermes:vec|4102444800"
sig  = HMAC-SHA256(UTF8(secret), UTF8(msg)).hex()
token = "tkh1." + b64u("t_vec") + "." + b64u("hermes:vec") + ".4102444800." + sig
```

三实现必须对同一 token 验证通过；对篡改 task_id 的变体必须拒绝。**任何实现改动需跑同一组向量**（黑盒用例固定包含）。

## 9. 明确非目标

- 数据面不做协议转换（openai↔anthropic）、不做重试、不做重排——纯透传
- 数据面不感知「用户是谁」（票面 task_id 是唯一身份）
- 数据面不做限流之外的用量控制（限额归控制面）

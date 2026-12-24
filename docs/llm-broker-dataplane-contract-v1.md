# LLM Broker 数据面契约 v1（阶段 1 冻结候选）

> 版本：v1（2026-12-05 起草，2026-12-16 t1 修订：中转 URL 改 `t1/{task_id}` 制式，真实上游不再进 URL；2026-12-20 t2 修订：票据密钥改为 `configs/security.json` 的 `llm_broker` 轮换池优先 + env 兼容回退，`tkh1` 格式与测试向量不变；2026-12-20 t3 修订：`llm_broker` 池/`key_rotation` 策略热加载与内置自动轮换；2026-12-20 t4 修订：轮换 `mode`/shared leader 两阶段与传播窗口，用户 JWT 池严格校验、011 未登记扫描与派生读开关见对应安全文档；2026-12-20 t5 修订：`llm_broker` 默认宽限按票 TTL+300s 余量推导（默认 70 分钟；显式不足拒绝轮换）、shared leader TTL 按启用域数放大与 CLI ports 绑定、last-known-good 等 Round9 修复，`tkh1` 格式与测试向量仍不变）。本文档是数据面（Python embedded / Python 独立进程 / Rust 二进制）的**唯一实现依据**——三种实现对本契约给出逐字节相同的响应即视为「同一契约」。修订需同步三实现+回归用例。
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
- **签名密钥（签发用一个，验签尝试一组；票面不含 kid，格式不变）**：
  - 优先级：`configs/security.json` 的 `llm_broker.secret_keys` + `llm_broker.kid_current`（轮换池）>
    env `GRAPE_LLM_TOKEN_SECRET`（单密钥兼容回退）> 开发/测试 keyring 派生
    `SHA256("llm-token:" + keyring_kid + keyring_key)`（仅 embedded；external 数据面无 keyring 可派生，
    必须显式配置轮换池或 env）。
  - 轮换池格式 `kid:secret,...`；每个 secret ≥32 字符，不得等于 `JWT_SECRET` 或 `jwt.secret_keys`
    任一 secret；`secret_keys` 非空时 `kid_current` 必须在池内（结构错误直接报错，不静默回退 env）。
    生产判据命中时弱密钥/复用密钥一律拒绝；开发/测试短值可用。
  - 签发只用当前密钥（`kid_current` 对应 secret；无池时用 env；均无时 embedded 用开发派生）。
- `exp_epoch` = 秒级 Unix；签发时 `exp = now + RUNTIME_TASK_TIMEOUT + 300`

### 3.2 验证算法（verify）

按序，首个失败即拒：

1. 按字面拆分：5 段、首段 == `tkh1`，否则 `TOKEN_INVALID`
2. b64u 解码 task_id/backend_name，`exp` 整数解析，失败 `TOKEN_INVALID`
3. `now > exp` → `TOKEN_EXPIRED`
4. **签名校验（多密钥尝试）**：对验签候选集合逐一做恒时 HMAC 比较，任一匹配即通过；全部不匹配 →
   `TOKEN_INVALID`。候选集合 = `llm_broker.secret_keys` 池内**全部**密钥 + 如仍设置的 env
   `GRAPE_LLM_TOKEN_SECRET` 旧密钥（可选，去重）；无池且无 env 时 embedded 用开发派生单密钥。
   `tkh1` 票面不含 kid，因此必须 try-all，不能只验 `kid_current`。
5. 失效名单查（`grape_t_llm_broker_revocations`，主键 `llm-broker-revocations:<task_id>`）：
   名单有行 → `TOKEN_REVOKED_OR_UNKNOWN`。票行（旧判据）已停写——**不得**按「无票行=吊销」实现，
   否则全部票被误判失效。

错误类别（HTTP 映射）：

| 错误 | HTTP | body |
|---|---|---|
| TOKEN_INVALID / EXPIRED / REVOKED / MISMATCH | 401 | `{"detail":"<原因字符串>"}` |
| 缺 token（无 Bearer/x-api-key） | 401 | `{"detail":"missing bearer token"}` |

承载头：`Authorization: Bearer <tk_>` **或** `x-api-key: <tk_>`（anthropic 引擎形态）。二者并存时 Bearer 优先。

### 3.3 密钥配置与轮换语义

- **配置优先**：`configs/security.json` 的 `llm_broker.secret_keys` + `kid_current` > env
  `GRAPE_LLM_TOKEN_SECRET`（**可选**兼容回退：单密钥、无 kid 轮换；首次上线直接用池时可省略）。`tkh1`
  格式与测试向量不变；票面不带 kid，所以**轮换期间旧票仍可验**——验签方逐一尝试池内全部密钥 + 如仍
  设置的 env 旧密钥。
- **轮换顺序（不能反）**：
  1. 新 kid:secret 加入**所有**签发/验签进程的 `llm_broker.secret_keys`（服务端/embedded 进程、
     `llm_proxy` 所在进程、external 数据面、Rust 数据面）；旧 kid 仍在池内；
  2. 把 `llm_broker.kid_current` 切到新 kid（此后新票用新 key 签）；
  3. 等待在途票据过期：用户票最大 TTL = `RUNTIME_TASK_TIMEOUT + 300s`；控制面 `ctr1` 票 TTL 30s；
  4. 从所有进程池中移除旧 kid（如仍设置 env 旧密钥，此时一并撤掉），旧票此后验签失败。

  内置 `key_rotation.domains.llm_broker`（默认关；仅已配置 `llm_broker.secret_keys` 时，env 回退域
  跳过）按同一顺序自动执行；自动轮换需显式声明 `key_rotation.mode`（单机 `single_host`；多实例/多主
  `shared` 且所有验签方共享同一份 `security.json` 的同一 realpath/挂载）：首轮只写基线，到期生成新 key，
  旧 current 按 `grace_minutes` 保留，到期后 prune；`shared` 下为 DB leader 锁 + 两阶段（stage 写
  pending → 等 `propagation_seconds` → finalize 切 current/prune），leader 不可用/DB 异常 fail-safe
  停摆不写；leader TTL 按启用域数放大（`max(120, propagation×启用域数+60)`）；独立 CLI 的 shared 操作
  需先绑定 kernel ports，端口未绑定/装配失败退出 1，不当作 leader busy。宽限必须 ≥ 当前票 TTL：省略时默认按票 TTL+300s 余量推导
  （默认 70 分钟），覆盖默认 `RUNTIME_TASK_TIMEOUT=3600 → 3900s（65 分钟）`并留余量；显式 grace 小于当前票 TTL
  时该域轮换被拒绝（`grace_ttl_error`）且 `--status` 给 `warnings`；调大任务超时后默认值随之放大。多机不自动分发配置：external/Rust 数据面
  必须共享同一配置并能在传播窗口内读到新池，否则保持自动关闭；文件锁仅单机、跨机互斥靠 leader。
  详见 `docs/security/key-rotation.md` §3/§7。
- **external 数据面与 `llm_proxy` 必须看到同一密钥集合**：外部形态没有 embedded keyring 可派生，
  必须显式配 `llm_broker` 轮换池或 env；`scripts/grape-broker-run.py` 启动时校验「config 池语法 +
  kid_current 在池内」或「env 非空」二选一（两者都空直接 `exit 2`；嵌入 keyring 回退跨进程不可用）。
  Rust 数据面由部署注入同一集合，实现按 §3.2 第 4 步 try-all。多主 `shared` 模式下所有数据面必须读取
  同一份 `security.json`（同一 realpath/挂载）并能在 `propagation_seconds` 内加载新池；不能热加载/同步的
  数据面必须先解决部署，否则不要开启自动轮换。
- **首次切到轮换池（分支前已在用 env 旧票）**：`GRAPE_LLM_TOKEN_SECRET` 在分支前可能已是既有生产 env
  （external/embedded broker 已用）。首次切到 `llm_broker` 池时，在途旧票 TTL ≤
  `RUNTIME_TASK_TIMEOUT + 300s`（控制面 `ctr1` 票 30s）；任选其一：
  1. **推荐**：把旧 env secret 作为旧 kid 纳入 `llm_broker.secret_keys`（无需 env），等一个票 TTL 后
     从池中移除旧 kid；
  2. 短暂保留 env `GRAPE_LLM_TOKEN_SECRET` 至旧票过期，再从所有进程撤掉；
  3. 接受至多一个 TTL 的旧票验签失败（任务侧按失败处理/重试）。
  这不是长期迁移窗口；**首次上线**（分支前无 broker env / 无在途旧票）直接用池即可，env 可省略。池非空
  时 env 不再用于签发、只作验签候选；生产判据下 env 旧密钥也须 ≥32 字符且不得复用 JWT 密钥（否则首次
  签/验即报错）。
- **配置生效**：`llm_broker` 池 / `kid_current` / `key_rotation` 策略属 `security.json` 热加载范围，
  变更约 1s 内自动生效（无需重启；external 数据面读取同一份 `configs/security.json` 时同样生效；独立
  主机须先同步同一密钥集合）。`GRAPE_LLM_TOKEN_SECRET` 等 env 变更仍需重启；启动门禁只在启动时执行。
  `security_config._load()` 的 TTL/文件指纹、`reload()` 与 `reload_if_changed()` 语义见
  `docs/security/key-rotation.md` §6。**last-known-good**：已成功加载过配置后，读取/解析失败、文件缺失、
  stat 失败、顶层非对象或已知字段类型错误 → 保留上次成功配置并告警，不清空、不降级生产判据；`reload()`/
  `reload_if_changed()` 只有成功才替换；文件恢复后自动重读。首次启动无 last-good 时缺失按空配置、坏
  JSON 返回空并重试，生产判据需同时用 `GRAPE_HOST_ENV`/DB prod 标记兜底（详见 §6）。管理台 LLM broker
  设置接口的 `secret_configured` 反映「config 池或 env 任一已配置」（只回布尔、不回显 secret）。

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
| 密钥来源 | `llm_broker` config 池 > env `GRAPE_LLM_TOKEN_SECRET` > 开发 keyring 派生 | config 池或 env（**无 keyring 派生**，两者都缺拒启） | 部署注入同一密钥集合（config 池或 env；不自行派生） |
| verify 1-4 段 | 同算法；签名校验对候选集合（池内全部 + 如仍设置的 env 旧密钥）try-all | 同算法、同候选 | 同算法（hmac crate；测试向量见 §8）；对注入的同一集合 try-all |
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

> `ctr1` 控制面票同样**不含 kid**、TTL 30s；与 `tkh1` 共用密钥候选集合（`llm_broker` 池内全部 +
> 如仍设置的 env 旧密钥），验签同样 try-all。密钥配置不可用时路由返回 503（提示配置
> `llm_broker.secret_keys` 或 `GRAPE_LLM_TOKEN_SECRET`），不返回裸 500。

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

密钥配置方式不改变上述向量：单 secret 场景等价「env 回退」或「池内只有一个 kid」；多密钥池下验证方对
全部候选逐一尝试，命中该向量的 secret 计算出的 sig 与向量一致即通过——`tkh1` 仍为 5 段、不含 kid，
格式与签名消息都不变。

## 9. 明确非目标

- 数据面不做协议转换（openai↔anthropic）、不做重试、不做重排——纯透传
- 数据面不感知「用户是谁」（票面 task_id 是唯一身份）
- 数据面不做限流之外的用量控制（限额归控制面）

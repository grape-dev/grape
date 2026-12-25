# llm-broker：env 开关退役，DB 单一权威 + 随机串票据演进（spec）

- 日期：2026-12-18（同日多轮裁定与追问收敛；当晚整理结构）
- 状态：已落码（feat/llm-broker-random-token → dev，PR !4547；§C 全部机制已实施并真机验证）
- 关联：`sandbox-improve/2026-12-16-llm-broker-stage3-c-plan-spec.md`、`repo-llm-credential-spec.md`
- 目标分支：grape dev

---

## 0. 全景：一个根因、三批实施

根因：**集群级的安全/形态语义，被锚定在逐机 env 这种无聚合面的部署事实上**。

| # | 症状 | 根因 | 解法 |
|---|---|---|---|
| 1 | 部分机器 env 没开 → 真 key 静默进沙箱，无告警 | 换票开关 `GRAPE_LLM_BROKER` 是逐机 env | §A：env 闸退役，DB 单一权威 + seed 分期 |
| 2 | 票据密钥两侧各配一份、配错恒 401 难排查、env 泄露面大 | HMAC 共享密钥结构 | §C：随机串+映射（推荐）+ 节点凭据 + 指纹 + 传输约束 |
| 3 | 管理台显示与集群实际不符 | 面板读本机进程 env 渲染集群状态 | §B 7.2 |

**实施顺序**：§A 与 §C **同批或紧邻落地**（用户裁定 2026-12-18：不要让 §A/§B 状态留太久，尽快过渡到随机串终态）。§A（env 闸退役）与 §C 前半（S1 映射表+S2 签发改道+S3 验票改道）都改 `apply_broker_env` 周边——**同一批动刀**，避免先落 §A 再改 §C 时同函数两次翻动；C2 节点凭据/C3 指纹/C4 传输校验紧随其后。§B 待议项中凡标注「§C 落地后消解/改写」的（7.1/7.2/7.3/7.5-A）**不单独实施**，直接按 §C 终态设计吸收；仅 7.4（现网 404）与 7.5-B（暴露面→C2 存储纪律）随批处理。§B 7.3/7.6 就此关闭不修。

---

## A. 主批：env 开关退役，DB 单一权威（已裁定）

### A1. 问题

| 判定 | 来源 | 粒度 |
|---|---|---|
| 是否换票（on/off） | env `GRAPE_LLM_BROKER`（`llm_broker.py:26`） | 逐机 |
| 票指向哪个数据面 | DB `grape_t_llm_broker_settings`（`resolve_target`） | 集群 |

1. **混合集群盲区**：env 没开的机器在 DB mode≠off 下真 key 进沙箱，全链路无告警（心跳不报 env、off 短路不打日志、worker 防御层标记不打）。安全退化为逐机自觉。
2. **"灾难闸"方向反了**：票据链出问题"关 env 重启"= 放真 key 进沙箱换业务连续。正确语义 fail-closed（拒签）——失败路径已全这么做。off 是一等直连，不兼任降级路径。

### A2. 裁决（2026-12-18）

1. **env 闸退役**：统一由 DB 单行表决定（off/embedded/external）。理由：①逐机 env 易错且前端感知不到；②无查库瓶颈——`get_settings()` 已 5s TTL 缓存（`llm_broker_settings.py:25/224-226`），保存即 `invalidate_cache()`，不一致窗口 ≤5s；③排障简化——LLM 异常看代码+DB 即闭环。
2. **seed 分两期**：P1（本期）seed=`off`——零行为翻转，目标实例管理台显式切 embedded 现网灰度；P2（约一周另提单）seed 改 `embedded`——翻默认安全，防"上线即全集群沙箱 LLM 挂"。两期独立可回滚；期间升级实例落 off，P2 后显式补齐。off 恒为一等直连（管理台显式切、有审计），票据链失效正解是 fail-closed 拒签。
3. **fail-closed 语义不变**：DB 读不了/签发失败 → `LLM_BROKER_TOKEN_ISSUE_FAILED`，不下发真 key。合法直连唯一路径=管理台切 off（≤5s 感知）。

### A3. 改动清单

| # | 位置（origin/dev 锚点） | 改动 |
|---|---|---|
| 1 | `runtime.py:2776`（`_apply_broker_token_server_side`） | 删首判 `if not broker_enabled(): return False`，以 `resolve_target` 为准 |
| 2 | `runtime.py:2909-2913` | 失败判定里 env 复查删除，只看返回语义（含 `reason`） |
| 3 | `llm_broker.py:26 broker_enabled()` | 调用方清零后删函数及模块头说明；不留兼容层 |
| 4 | `llm_broker.py:101`（`apply_broker_env`） | 移除内部 `broker_enabled()`（服务端已前置） |
| 5 | 部署文档/runbook | 删「`GRAPE_LLM_BROKER=on` 加 env+重启」；管理台三态成唯一配置面；存量 env 行无害可清理 |
| 6 | 心跳对账 | 不做（单一事实源后无第二真相） |
| 7 | `llm_broker_settings.py:46` seed | P1 改 `'off'`（现 'embedded'）；P2 另提单改回 |
| 8 | 已建表存量库 | seed 不回改现行为；灰度走管理台显式切 |

**不动**：`GRAPE_LLM_BROKER_ENABLED=1` 票内标记+worker 防御层（校验换票结果正确性，与开关无关）；`GRAPE_LLM_BROKER_MODE/URL` env（表缺失 seed/external 进程发现）；数据面/meter/审计链。

**存量注意**：现网实测存在 DB 行已 embedded（migration seed）而 env 闸未开的实例——env 闸删除瞬间即开始换票。P1 上线时此类库先管理台切回 off 再灰度。

### A4. 迁移与兼容
- 不新增迁移（`202612170005` 已存在），P1 仅改 seed 值。
- 升级：拉 dev → 重启四进程 → 存量 embedded 行切 off（如需灰度）→ 管理台显式切 embedded 验证。
- 回滚：管理台切 off（≤5s、审计）；或回退代码（env 闸恢复，off 缺省=直连）。

### A5. 验收阶梯（真链路）
1. **干净实例默认 off**：不设 env、跑迁移、发任务 → 真 key 直连任务正常。管理台切 embedded → ≤5s 新任务三证：worker 日志 `llm_broker: url=proxy`、`obs_llm_usage` `source='llm_broker'`、沙箱 env `_LLM_API_KEY` 为票据形态（§A 阶段=`tkh1.*`；§C S2/S3 落地后=不透明随机串、无 tkh1 结构，见 S8）（completed+token 上报不能证中转）。
2. **off 切换**：≤5s 新任务直连，审计 `updated_by` 正确。
3. **fail-closed**：形态表不可读 → `LLM_BROKER_TOKEN_ISSUE_FAILED`，不下发真 key。
4. **回归**：契约测试全绿；`grep -rn broker_enabled src/` 零残留。

---

## B. 待议小项（未拍板；实施 §A 不必连带）

> 各项标注了「§C 落地后的归宿」——§C（随机串+节点凭据）落地会消解/改写其中几项，排期时先看归宿再决定是否单独修。

### 7.1 票据密钥载体：env vs `llm_broker.json`
现状 external 两侧各配同值（server 实例 env + 第五进程 EnvironmentFile），逐机×两落点无聚合面。候选：并入 `configs/llm_broker.json` 单值文件两侧共读（600、禁进 git/日志/管理台回显），与 external secret 既有纪律同构。env 方案理由（生命周期绑定、启动位 fail-fast）需对照裁决。
**§C 归宿**：S4 落地后票据密钥退役，本项问题域缩小为「通道凭据（C2）的载体」——大概率并入 C2 的 proxy 配置文件方案一并拍板，不单独修。

### 7.2 管理台「票据密钥」行语义
`llm_broker_admin.py:49` 读 mgmt 本机 env 布尔渲染集群状态——多实例下假警告/假安全两型皆出。修法：①embedded 显「派生密钥（keyring）」正常态；②external 改验票方实测权威；过渡期宁可隐掉本机 env 布尔。
**§C 归宿**：随机串方案下面板应显示「节点凭据状态/验票方实测」（C2 的 enabled+last_seen），而非「GRAPE_LLM_TOKEN_SECRET 有无」——若 §C 排期近，本项直接按 C2 形态设计，跳过过渡修法。

### 7.3 `GRAPE_LLM_TOKEN_SECRET` 跨形态粘性
env 恒优先不看形态（`token.py:71`）——切回 embedded 后密钥来源静默固定、泄漏面残留。待议：embedded 是否忽略 env 只用 keyring 派生（在途票 ≤65min 自愈）；至少契约文档钉明「env 跨形态恒生效」。
**§C 归宿**：随机串落地后票据密钥整个消失，本项**自动消解作废**；仅在过渡期（纯 §A 状态、§C 遥遥无期）值得修。

### 7.4 现网实证缺口
存量实例上线前必做路由探针：`GET <入口>/api/llm-proxy/t1/<task>/models` 无票应 **401**（门挂载+验票在跑）；**404** = nginx 无 `/api/llm-proxy/` location 或 worker 进程版本旧——数据面从未服务过流量，而面板可能已显 embedded（migration seed）。判别：nginx grep location + 绕过 nginx 直打 worker 端口。提醒：路由探测≠真验票，终验看票据三证。
**§C 归宿**：不受影响——部署问题与票据制式无关，无论 §A/§C 都要先修。

### 7.5 票据密钥安全补强：熵校验 + 暴露面
- 澄清：HMAC-SHA256 为 PRF，任意多 (消息,tag) 不能反推密钥，算法不用换。
- 缺口 A：`token.py:71` env 原样使用零校验——弱口令离线穷举，且同密钥签 ctrl 票（`_ctrl_secret()` 复用 `shared_secret()`）。修法：两侧同判据强制 ≥32B 随机、不足 fail-fast。
- 缺口 B：env 密钥在 `/proc/environ`、`ps eww`、systemd dump、`.bak-*` 备份可读。修法按硬度：①systemd `LoadCredential=`；②600+备份纪律（仅降面）；③并入 7.1 json 文件。
**§C 归宿（拆开看）**：缺口 A 随 S4 密钥退役**自动消解**——是否单独修取决于排期：§C 紧随 §A 则跳过（不给将死的代码打补丁），§C 遥遥无期则先落（当前真风险）。缺口 B 对**通道凭据**（C2）依然成立，转挂为 C2 的存储纪律（600/LoadCredential），不随密钥退役消失。

### 7.6 Ed25519（次选）
非对称消除验票方伪造能力，但保留自包含票（元数据+吊销窗口）且多私钥保管——被 §C.1 对比降为次选，详见 §C.1 表。
**§C 归宿**：已被 C.1 推荐方案取代；仅当随机串方案被否（如映射表可用性不可接受）时复活。

---

## C. 结构演进（推荐已定，待拍板）

### C.1 三候选对比（安全四准则按权重：①验票方被攻破能否伪造 ②凭据元数据泄露 ③可签发权威分布 ④fail-closed）

| 维度 | HMAC 现状 | Ed25519 | 不透明随机串+映射（**推荐**） |
|---|---|---|---|
| 验票方被攻破→伪造任意票/ctrl 票 | **能** | 不能 | 不能 |
| 票面泄露元数据 | task_id/backend 明文 | 同（自包含） | **零** |
| 可签发权威份数 | 4 进程+第五进程+env+备份 | 1（server 私钥） | 0 份「能签的密钥」 |
| 吊销 | 名单表+缓存 TTL ≤60s | 同 | **删行即废即时** |
| 可用性依赖 | 零（本地验签） | 零 | 缓存未命中依赖权威，fail-closed |
| 成本 | — | 私钥保管+Rust 验签 | 映射表（存哈希）+写入 |

**推荐理由**：把「任何可签发的东西」从所有验票进程拿掉，唯一权威收回到服务端状态（本来持真 key，不新增信任根）。Ed25519 保留自包含票（元数据+吊销窗口仍在）；HMAC 给验票方万能钥匙，在「worker 可被篡改/用户可自装」威胁模型下垫底。

**方案**：沙箱 `_LLM_API_KEY` 换为不透明随机串（≥256-bit）；服务端映射 `token_hash(SHA-256) → (task_id, backend, exp)`，proxy 凭串查映射取真 key。

**通信量**：external resolve+缓存已是现状骨架（`_CTRL_CACHE` TTL 60s/上限 1024）；不新增跨进程通信——embedded 查本地 DB，external 命中零通信、未命中一次 `/resolve-token` 往返（节点凭据鉴权）；量级=每 task 每 TTL 一次。

**共享密钥答复**：票/验票层零共享密钥；proxy↔控制面通道仍需**通道鉴权凭据**（权限上限=查已有映射，不可签发），ctr1 票与 `_ctrl_secret()` 复用 `shared_secret()` 已退役（2026-12-22）：控制面通道唯一鉴权=每节点一凭据（C2）。embedded 无通道凭据需求。

**执行纪律**：①映射只存 token_hash；②token 熵 ≥256-bit；③绑 `(task_id, backend, exp)`，exp ≤65min（可收紧短 TTL/单次使用）；④resolve 留审计+计数；⑤缓存 TTL 尽量小；⑥token 只走 header/TLS 不进 URL/日志；⑦权威不可达 fail-closed 绝不回退。

### C2. 每节点通道凭据（通俗版：每台 proxy 一张可单独吊销的门禁卡）

前提：节点标识 `GRAPE_BROKER_NODE` 已存在但仅自报（`X-Broker-Node` 头，`llm_proxy.py:409`），未鉴权。

| 项 | 设计 |
|---|---|
| 凭据形态 | 每节点 bearer key（32B 随机，show-once）：`X-Broker-Node-Id` + `Authorization: Bearer *** bearer 非 HMAC：服务端只存 sha256 即可验（`hmac.compare_digest`），库泄露不产可用凭据 |
| 服务端存储 | 新表 `grape_t_llm_broker_nodes(node_id PK, secret_sha256 UNIQUE, enabled, created_at, revoked_at, last_seen_at, note)` |
| 签发 | 管理台/CLI 生成，仅响应回显一次，库只写 hash；写入 proxy 侧 600 文件（或 LoadCredential / llm_broker.json） |
| 鉴权点 | `/resolve-token`、`/usage` 挂 `require_node_auth`；失败 401/403（指纹不符）；审计落 node_id；last_seen_at 顺带记；旧 `/resolve` 过渡通道已删除 |
| 吊销 | `enabled=0` 拒绝新换票（下一请求 401）；proxy 周期心跳被拒后清空凭据缓存并退役（延迟上界=心跳周期） |
| 轮换 | 签新→写 proxy 文件→重启→旧废；空窗 ≤ 缓存 TTL |
| 过渡 | 已落地：ctr1 票退役，节点凭据是控制面唯一通道鉴权（2026-12-22） |
| 不适用 | embedded（同进程/本地库无通道调用） |
| 验收 | 无/错凭据 401；禁用后下一请求 401；两节点独立吊销互不影响；审计 node_id 正确；库内只有 sha256 |

### C2.1 管理台节点管理页（C2/C3 的操作入口，没有它凭据表建了也没法用）

**性质**：纯配置面（对齐「面板不渲染数据面实时值、不做主动探测」既有裁定）。所有展示列都来自**被动落库的事实**，零主动探测。

**节点列表列定义：**

| 列 | 来源 | 用途 |
|---|---|---|
| node_id / 分组 | `grape_t_llm_broker_nodes` | 身份与归组（分组仅为逻辑标签，C3：一机一凭据） |
| 凭据状态 | 行存在 + `enabled` | 已签发/已吊销；**secret 值永不回显**（show-once 只在签发响应出现一次，无复制按钮） |
| 指纹状态 | 指纹哈希 + mismatch 待确认队列 | 已绑定 / 待首次采集（`pending_fp_sha256` 空）/ **待确认**（候选指纹+来源 IP，可一键采纳）/ 免检（容器场景标记） |
| 启用开关 | `enabled` | 吊销/恢复动作落点 |
| 最后活跃 | `last_seen_at`——resolve/usage 真实请求顺带写 | 死活判据（上次来查表时间）；记录事实，不做健康探测 |
| 异常计数 | `broker_ctrl_audit` 聚合：401/403/fingerprint_mismatch 次数 | 滥用/误配信号，不另建心跳 |

**页内操作（均写审计行：谁/何时/对哪个 node）**：新建节点（show-once 回显，指纹可留空待采集）｜吊销/恢复（enabled 翻转）｜指纹候选→一键采纳/绑新指纹（旧的作废）｜标记免检。

**边界三不**：①不主动探测渲染「数据面是否活着」（死活看 last_seen+异常计数，不回 dataplane_probe 老路）；②secret 任何形式回显；③数据面实时值（QPS/延迟/上游状态）——那是 `/llm-gw/metrics` 的事。

**连带**：①「待确认」队列在节点列表外**聚合展示**（管理员不必逐台翻页即见 mismatch）；②新增审计事件与 broker_ctrl_audit 同表或相邻（node 维度可查）。

**验收**：新建节点→列表出现且凭据状态正确、secret 不可再取；吊销→下一请求 401 且列表即时反映；指纹待确认→聚合区可见→确认后消失且新指纹生效；异常计数与审计行对得上；全程零主动探测请求。

### C3. 机器指纹绑定（已采纳：不一致需管理员显式确认；一机一凭据）

- **边界**：防「凭据文件外流后异机使用」（告警+需额外动作），不防机器被攻破（指纹源与凭据一起被读走）。
- **一凭据多机：不做**——1 凭据=1 台机器，节点降为分组标签；多机场景=N 凭据+1 组。
- **设计**：指纹=`sha256(/etc/machine-id)`（或 VM product_uuid），头 `X-Broker-Node-Fp`；服务端存指纹哈希；登记时可显式填指纹，也可留空=待首次采集；节点首次带有效 node_id+secret 来访（数据面启动时主动调 `POST /api/runtime/llm-broker/node/presence` 自报，无需等业务请求）时，服务端只把自报指纹记入 `pending_fp_sha256` 候选并仍回 403（SSH first-use 式，**绝不自动放行**），管理台列表一键「采纳指纹」后才绑定生效；绑定后不一致→403+审计 `fingerprint_mismatch`+管理台待确认（显旧/新指纹+来源 IP），确认真换机才绑新指纹、旧作废；重装/VM 克隆/容器无稳定指纹→节点标记「无指纹校验」降级。
- **验收**：匹配 200；不匹配 403+审计+待确认；确认后新指纹生效旧失效；无指纹头 403（除免检节点）。

### C4. 控制面通道传输安全
现状：同机环回明文 http（`CONTROL_URL=http://127.0.0.1:38083`，`deploy/llm_broker.env.example:23`，可接受）；跨机非环回 http 由 `grape-broker-run.py` 拒起（exit 2）。三档：①环回 http 保留，但 **CONTROL_URL 非环回却用 http → proxy 拒起**（fail-fast，已落码）；②跨机强制 https（不关证书校验）+ 安全组只对 proxy 段；③mTLS 可选演进。

### C4.5 数据面端点白名单（已落码：非 LLM 接口一律拦截）

**原则**：数据面只放行「沙箱 agent 调 LLM 必需」的端点；其余一律 404——真 key 永不发往 provider 的非 LLM 面（防 agent/其装载的包探测账户、文件、组织信息）。

**各端点放行依据**（为什么它在单上）：

| 端点 | 方法 | 放行依据 |
|---|---|---|
| `chat/completions` | POST | OpenAI 生态 agent 的主推理通道——所有 SDK/框架（langchain/openai sdk/litellm…）默认调它 |
| `responses` | POST | OpenAI 新一代推理 API（内建工具/多轮状态），新 agent 框架（agents sdk）默认走它；支持流式 |
| `responses`（GET） | GET | responses 是**有状态** API：`previous_response_id` 续轮/断点重取按 id 拉历史，没有 GET 列表 agent 无法续会话 |
| `responses/{id}` | GET | 同上——单条取回（spec §C：id 只在 GET 前缀族，POST 到任意 id 段不放） |
| `completions` | POST | legacy 补全：部分轻量 agent/老 SDK 仍用；成本同推理面，无额外暴露 |
| `embeddings` | POST | RAG/记忆检索必需——agent 框架（含本平台内记忆组件）将任务文本向量化 |
| `messages` | POST | Anthropic 生态 agent 主推理通道（claude sdk/claude-code 类引擎） |
| `complete` | POST | Anthropic legacy 补全：老引擎兜底，同 completions 理由 |
| `models` | GET | agent 启动期**选型**必需：列可用模型清单决定调哪个推理端点；只读、无敏感负载 |
| `models/{id}` | GET | 模型详情（上下文窗/能力/限额）——选型与降级决策需要；前缀族 GET-only |

**不放行的典型面**（这些是 provider 的账户/资产/管理 API，agent 无业务理由调用）：
`files`（文件上传下载）、`uploads`（大文件分片）、`batches`（批处理任务）、`fine_tuning`（训练作业）、`vector_stores`（平台托管存储）、`containers`（code interpreter 沙箱）、`organization/*`、`admin/*`、`audit/*`（账户与治理）、`realtime`（语音会话）、`threads/*` / `assistants/*` / `evals/*`（OpenAI 平台管理面）、`images/*`、`audio/*`（多模态生成——按需评审后进白名单，不是默认开）、`billing/*`（账单）、`moderations`（审核面）。

**判定语义**：
- 推理端点拒 GET（防 key 进查询串的探测用法）；models/responses 查询拒写方法；
- 版本段 `/v1`~`/v8` 自动剥除——三家 base_url 带/不带版本段统一处理；
- 闸门位置在**验票之后、并发准入与上游请求之前**——404 不消耗并发名额，不碰上游，也不给「枚举端点」留时序侧信道；
- 未命中白名单统一 404（与「路由不存在」同形，不回 403——不给探测者区分「面存在但被禁」的信号）；
- **白名单为代码常量**：放行面扩缩是代码评审事件（新端点=新增 provider 能力，需对照上表依据过审），不是运维开关——运维开闸等于把「key 能去哪」的决定权交给运行时；
- **后期演进（已落码，本节定稿）**：白名单 DB 面随 C4.5 同期落地——`grape_t_llm_broker_settings.allowed_endpoints` 列（迁移 202612240005，JSON 数组文本（rebase 改号：原 202612210004 与 issue7401/7074 撞号），形如 `["GET models/config", ...]`；空=只用代码底座）。理由：白名单有**两处数据面实现**（embedded=Python 路由、external=独立进程，将来 Rust 第三处），写死常量必漂移；DB 是唯一共享事实源。**写入边界（安全底线）**：管理台唯一写入口 `validate_allowed_endpoints`——仅接受 GET/POST 方法，并按显式首段允许集收口（GET 仅 `models`/`responses` 只读族，POST 仅 `chat`/`responses`/`completions`/`embeddings`/`messages`/`complete` 推理族），未登记首段（`files`/`uploads`/`organization`/`admin`/`billing`/`threads`/`assistants`/`evals`/…）任何写法 400 拒绝；转发判定 `_llm_api_endpoint_allowed` 对 extra 复用同一判定（写入口被绕过/旧库存量同样不放行）；**DB 只能在代码底座上追加，不能收缩底座、不能放行管理面**（管理台被攻破≠白名单失守）。
- **按任务快照取用（proxy 不重复取）**：任务**首请求**时取一次（embedded：随 settings 读，settings 自带 5s TTL；external：随 /resolve-token 响应与凭据同批下发，缓存命中也按缓存结果补齐快照，零额外往返、零 DB 读），快照钉任务（`_TASK_ENDPOINTS` + TTL），任务期内顺序/并发/缓存命中请求都不重取，TTL 到期或显式释放才清；**变更生效点=新任务**——进行中任务不中途变规则（避免「白名单收窄把跑了一半的流量掐死」的排障噩梦）。判定序：代码底座命中即放行（DB 无权收缩）→ 底座未命中查任务快照 extra（方法+端点精确/前缀匹配）→ 都不中 404。
- **测试看护（每一行放行都有钉面）**：`tests/runtime/test_llm_broker_path_allowlist.py`——放行面 12 例（三 provider × 各端点 × 版本段变体）+ 拦截面 15+ 个管理面双方法 + **真路由 404 钉面**（起真实 app 打真 HTTP，钉「闸门在转发路径上生效」）+ 放行面 SSE 上游走通对照；`tests/runtime/test_llm_broker_endpoint_allowlist_db.py`——写入口边界 6 例（None 保留/空清底/只读接受/管理面拒/写方法拒/坏格式拒）+ 底座不可收缩 + 按任务快照取一次 + settings 写读回真表。改白名单必须同时改钉面，评审可见。

### C5. 实施路线（S1–S8）

**排期（2026-12-21 定，按「§A+§C 同批、不留中间态」裁定**合并为一单**）**：

| 批次 | 内容 | 预估工时 | 里程碑 |
|---|---|---|---|
| **M1 全量主批**（一个 dev 分支，一次 PR） | §A 改动清单 1-8（env 闸删除+seed P1=off）＋ S1 映射表迁移＋ S2 签发改道＋ S3 验票改道＋ C2 节点凭据＋ C2.1 节点管理页＋ C3 指纹绑定＋ C4 传输校验＋ §B 7.4 现网 404 修复 ＋ 7.5-B 通道凭据存储纪律（600/LoadCredential）＋ S7 Rust 数据面同步 | 5-6 天（迁移 0.5d / 签发+验票改道 1.5d / 节点凭据+管理页 1.5d / 指纹 0.5d / 传输校验 0.5d / Rust 0.5d / 自测+契约扩展 0.5d） | dev 分支推送 → 平台流水线 QA 报告（push 后 ~25min）→ 修复迭代 |
| **验收批**（真链路） | S8 三证（随机串形态）+ A5 阶梯（off 切换/fail-closed/零残留）+ C2/C3/C2.1 各自验收条 | 1 天 | 灰度实例现网流量验证（前期默认 off） |
| **P2 seed 翻转（唯一独立小单）** | `llm_broker_settings.py:46` seed `off`→`embedded`（一行+回归） | 0.5 天 | 约**一周后**、灰度现网三证充分后提单合入——默认档从 off 翻 embedded |

**关键依赖与顺序约束**：
- M1 内部：S1（表）→ S2（签发）→ S3（验票）严格串行（S2 写 S1 的表、S3 读）；§A env 闸删除与 S2 同一函数一次改完；
- 契约回归（embedded|external 共用断言）在 M1 内先行扩展，Rust 数据面随批同步；
- **P2 是唯一独立小单**：只改 seed 一行，gate = 灰度实例现网三证 + 约一周观察（§A2 裁定不变）；P1 期间所有实例默认 off，目标实例管理台显式切 embedded 用现网流量验证。

**风险缓冲**：现网 grape-dev 404（§B7.4）在 M1 修——不阻塞开发（本地可全链验证），但阻塞灰度实例上现网，随批处理。

| 步骤 | 位置（origin/dev 锚点） | 内容 |
|---|---|---|
| S1 映射表+迁移 | runtime 域新表 + `db_setup` 迁移 | `grape_t_llm_broker_tokens`（token_hash PK、task_id、backend、exp、created_at、used_at/use_count 可选） |
| S2 签发改道 | `runtime.py _apply_broker_token_server_side` + `llm_broker.apply_broker_env` | `_build_token` 处改「生成随机串+写映射行」；写失败 fail-closed |
| S3 验票改道 | `llm_proxy.py` 验票分支 + `llm_broker_control.py` `/resolve-token` | embedded 按 token_hash 查本地映射；external `/resolve-token` 收随机串+节点凭据（C2）；旧 `/resolve` 过渡通道已删除 |
| S4 ctrl 票/共享密钥退役 | `_ctrl_secret`、`token.shared_secret` | 已落地（2026-12-22）：ctr1 票/`_ctrl_secret` 删除，`/usage` 改节点凭据；`GRAPE_LLM_TOKEN_SECRET` 不再参与 broker 鉴权 |
| S5 URL 脱敏 | `llm_broker.broker_base_url` | `/t1/{task_id}` 脱敏留 t2，不阻塞 |
| S6 吊销 | `llm_broker_revocations` | 吊销=删映射行即时；旧名单表随 t1 退役 |
| S7 Rust 数据面 | 契约回归套件 | 契约文档 `docs/llm-broker-dataplane-contract-v1.md` 出 t2 版同步 |
| S8 验收 | 真链路 | 三证新形态：随机串（无 tkh1 结构）/`obs_llm_usage`/worker 日志；另验吊销即 401、未命中 401、库内只有 hash |

---

## D. 部署指南（新规划最终形态，含示例）

**embedded 无独立 proxy 进程**，只有 server 侧。external 双侧配置如下。

### D1. embedded 形态（单机/同机，最常用）

**Server 侧全部配置：**

| 配置 | 位置 | 含义 | 示例 |
|---|---|---|---|
| 形态三态 | DB `grape_t_llm_broker_settings`（管理台设） | `off`=直连（P1 默认）/`embedded`=进程内换票 | 管理台切换，无 env |
| 形态表 seed | 迁移自动 | P1 `off` / P2 `embedded` | 无需手工 |
| （遗留）`GRAPE_LLM_BROKER` | `/etc/grape/grape-<实例>.env` | **不再被读取**，可清理 | 删除该行 |
| `GRAPE_LLM_TOKEN_SECRET` | 同上 | **不必配**（embedded 走 keyring 派生）；误留使密钥来源静默固定（§7.3） | 不配 |
| 票据验票 | 自动 | worker 进程内路由，与签发侧同 keyring 派生 | 无需配置 |
| nginx | `/etc/nginx/conf.d/grape-<实例>.conf` | `/api/llm-proxy/` → worker 上游；SSE 关缓冲 | 见下 |

nginx 示例（dev 各实例 conf 已有，检查即可）：

```nginx
location /api/llm-proxy/ {
    proxy_pass http://grape_worker;           # worker 进程上游（按实例实际 upstream 名）
    proxy_set_header Host $host;
    proxy_buffering off;                     # SSE 透传必须
    proxy_read_timeout 600s;
}
```

**验证**：`curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:<port>/api/llm-proxy/t1/probe/models` → **401**=门挂载+验票在跑（404=路由没挂）。

### D2. external 形态（proxy 独立第五进程）

**Server 侧（主控机）：**

| # | 动作 | 配置/文件 | 含义 | 示例 |
|---|---|---|---|---|
| 1 | 建表 | 迁移自动 | `grape_t_llm_broker_tokens`（随机串映射）+ `grape_t_llm_broker_nodes`（节点凭据） | 随 dev 升级自动 |
| 2 | 形态切换 | 管理台 | mode=`external`，填数据面 URL+前缀（URL 缺配 fail-closed 拒切） | 入口 `https://g.example.com`、前缀 `/llm-gw` |
| 3 | 签发节点凭据 | 管理台「新建节点」 | node_id+secret（**只显示一次**；库只存 sha256） | `node_id=broker-sh-1` |
| 4 | 登记机器指纹 | 管理台同页 | 指纹可留空：节点首次带凭据来访自报候选，管理台列表一键「采纳指纹」绑定（SSH first-use 式，不自动放行）；也可直接填 | 留空 → 首访后列表出现候选 `ab12…` +「采纳」 |
| 5 | 控制面监听 | worker 进程已有 | `/resolve-token`、`/usage` 在 worker 端口上（节点凭据鉴权） | 无需新配 |
| 6 | 传输约束 | env 校验自动 | CONTROL_URL 非环回却用 http → proxy 拒起（C4） | 跨机必须 https |

Server 侧 env（`/etc/grape/grape-<实例>.env`）变量含义（external 下）：

| 变量 | 含义 | external 下 |
|---|---|---|
| `GRAPE_LLM_BROKER_MODE` | 表缺失时 seed/形态回退；独立数据面进程形态 | 不再权威（DB 为准）；`grape-broker-run.py` 已强制注入 `external`，部署 env 无需写 |
| `GRAPE_LLM_BROKER_URL` | external 数据面入口（表 `broker_url` 缺省回退） | 建议只留 DB，env 可清 |
| `GRAPE_LLM_TOKEN_SECRET` | 票据签名密钥（签票侧） | 已退役：ctr1 票退役后不参与 broker 通道鉴权，无需配置 |

**Proxy 侧（数据面机）**——一份配置文件 `/etc/grape/llm_broker.env`（chmod 600，systemd `EnvironmentFile`）：

| 变量 | 含义 | 示例 |
|---|---|---|
| `GRAPE_LLM_TOKEN_SECRET` | **已退役**（ctr1 票退役后不再被 broker 进程使用，无需配置） | — |
| `GRAPE_BROKER_NODE_ID` / `GRAPE_BROKER_NODE_SECRET` | （新方案）本节点凭据：查表通道鉴权，不能签票 | `broker-sh-1` / `<32B 随机 show-once>` |
| `GRAPE_BROKER_NODE_FINGERPRINT` | **不写**：进程自动按 `/etc/machine-id` 计算并上报；写进 env 会与 secret 同处泄露，等于把异机重放的第二因子一起送出去（仅测试/特殊覆盖才设） | — |
| `GRAPE_LLM_BROKER_CONTROL_URL` | 控制面（server worker 端口）地址；同机环回 http / 跨机 https | 同机 `http://127.0.0.1:38083`（基线 worker 端口，对齐 `deploy/systemd/grape-worker-server.service`；001 过渡口径为 8083 等，按实例实际替换）；跨机 `https://ctrl.example.com` |
| `GRAPE_BROKER_NODE` | 节点标识（审计/限流键） | `broker-sh-1` |
| `GRAPE_LLM_BROKER_PORT` | 本进程监听端口（默认 8085，仅环回） | `GRAPE_LLM_BROKER_PORT=8085` |
| `GRAPE_LLM_BROKER_DATAPLANE=1` | 进程角色标记 | `grape-broker-run.py` 已强制注入 `1`，部署 env 无需写 |

**启动守卫**：`GRAPE_BROKER_NODE_ID` / `GRAPE_BROKER_NODE_SECRET` 任一为空 → 独立进程 `exit 2`（fail-fast；ctr1 票退役后缺节点凭据=每请求 401，启动即拒）。

**签票前闸门（2026-12-22）**：external 下 `resolve_target()` 校验 `llm_broker_nodes.has_ready_node()`（至少一个 enabled 且指纹已绑定或免检；待首次采集/待确认候选不算）；无就绪节点 → reason=`external_node_unconfirmed`，不签票、不下发中转 URL（沙箱流量不会先流向未确认节点）。管理台「中转形态配置」页在 external 下显示该闸门就绪状态与「去配置节点」入口。

Proxy 侧 systemd 要点（`/etc/systemd/system/grape-broker-proxy.service`）：

```ini
[Service]
EnvironmentFile=/etc/grape/llm_broker.env     # 600；更硬可换 LoadCredential=
ExecStart=/opt/grape/.venv/bin/python /opt/grape/scripts/grape-broker-run.py
# 缺必配项启动即 exit 2（fail-fast）；跨机 http 非环回同拒（C4）
```

Proxy 侧对外 nginx（入口机）：

```nginx
location ~ ^/llm-gw/ {
    rewrite ^/llm-gw/(.*)$ /$1 break;
    proxy_pass http://127.0.0.1:8085;        # 数据面进程（可跨机）
    proxy_buffering off;                     # SSE 必须关
    proxy_read_timeout 600s;
}
location ~ ^/llm-gw/_internal { return 404; } # 内部端点挡板
```

**上线 checklist（proxy 一台 ≈5 分钟）**：
1. 管理台新建节点 → 存好 show-once secret；
2. 管理台登记节点（指纹可留空；节点首次来访后列表出现候选指纹，点「采纳指纹」）；
3. 写 `/etc/grape/llm_broker.env`（600）→ `systemctl start grape-broker-proxy`（缺配即拒起，不会半死）；
4. nginx 挂 `/llm-gw/` → 管理台把该节点 enabled；
5. 验证：无票 `GET /llm-gw/api/llm-proxy/t1/x/models` → 401；错误节点凭据打控制面 → 401；指纹不符 → 403+待确认。

**日常运维三动作**：吊销＝后台 `enabled=0`（新换票即刻 401，proxy 周期心跳被拒后清缓存退役）；换机＝后台确认新指纹绑定；轮换＝签新→写文件→重启→旧废（空窗=重启窗口）。

### D2.1 新强制节点凭据 env 的升级/兼容矩阵（F9）

`GRAPE_BROKER_NODE_ID` / `GRAPE_BROKER_NODE_SECRET` 为 proxy 进程必配项（缺失 exit 2）；旧 `GRAPE_LLM_TOKEN_SECRET` 不再参与 broker 鉴权，且旧 `/resolve` 通道已删除——server 与 proxy 需同批升级，无新旧并存窗口。

| 场景 | 旧配置 | 新配置/动作 | 启动与运行行为 |
|---|---|---|---|
| 全新部署 | — | 管理台签发节点凭据 → 写 600 文件 → 启动 proxy | 缺任一新 env 启动 exit 2（fail-fast） |
| 存量 external 升级 | 旧 `GRAPE_LLM_TOKEN_SECRET`/共享密钥配置 | 升级前在管理台新建节点凭据（show-once），写入 proxy 的 600 env 文件，再同批重启 proxy 与 server | 旧 env 可保留但被忽略；缺新 env 启动 exit 2，不静默半死 |
| 配置变更/轮换 | 旧 secret | 管理台 rotate → 新 secret 写入 proxy 600 文件 → 重启 proxy | 旧 secret 立即失效；写入后未重启期间调用被拒（空窗=重启窗口，非信任旁路） |
| 吊销 | 无需改 env | 管理台 `enabled=0` | 新换票即刻 401；proxy 下次周期心跳被拒后清空 `_CTRL_CACHE` 并退役（延迟上界=心跳周期），无需手工清缓存 |
| 恢复 | — | 管理台 `enabled=1` 或采纳新指纹 | proxy 下次心跳通过后自动恢复（`_reinstate_dataplane_node`） |
| 非 root/容器 | systemd root 示例 | env 文件 600 且归属运行用户；或 systemd `LoadCredential=`；无稳定 machine-id 的容器用 `fp_exempt` | 与 root 相同：缺凭据 exit 2；指纹免检仅跳过指纹因子，凭据仍必验 |
| 回退 | — | 需同时回退 server/proxy 代码与配置 | `/resolve` 已删，不支持只回退一侧的共存窗口；回退前按运维窗口停流量 |

周期心跳与离线阈值：`GRAPE_LLM_BROKER_NODE_HEARTBEAT_S`（默认 30s）与 `GRAPE_LLM_BROKER_NODE_OFFLINE_S`（默认 3×心跳周期）由 `llm_broker_nodes` 单一判官消费；就绪闸门只认「启用 + 指纹已确认/免检 + 心跳未过期」。

### D3. 与现状部署的差异（一句话版）
- server：从「保管并分发一把万能钥匙、祈祷两侧抄一致」→「发门禁卡 + 记指纹」——配错可见（401+待确认告警）；
- proxy：从「抄对一把共享 secret」→「领一张绑指纹的工牌」——泄露半径单机，可单独吊销；
- 沙箱：拿到的从「可读出 task_id 的 tkh1 票」→「不透明随机串」。

---

## E. 跳过了什么 / 未验风险

- 5s TTL 多进程独立失效时序未实测（集群收敛上界仍 5s 量级）。
- 升级行为翻转对存量直连依赖方未盘点——预期不存在，实施时升级说明声明破坏性。
- external env seed 与 DB 不一致的收敛语义沿用 stage3-c 计划，本 spec 不覆盖。
- §C 全部条目（随机串/节点凭据/指纹/传输校验）已落码并随 PR !4547 真机验证；仍未验证的风险：50tps 吞吐与 p95/p99 时延压测未执行（A3/A4），5s TTL 多进程独立失效时序未实测。
- 部署机 `/etc/grape/` 的 env `.bak-*` 备份常含 secret——升级指南注明：备份不入 tar/工单/git，清理前逐个确认。

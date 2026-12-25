# 全局 Worker 与沙箱 Provider 设计（对外公开版）

> **读者**：平台运维、集成方与二次开发者。
> **范围**：全局沙箱 Worker 的执行模型、对外契约与响应口径、数据保留、可观测性。
> **口径**：本文只描述可公开的实现约束与契约行为。内部主机名、实例编号、凭据
> 标识、内网地址、验收记录与工单坐标不在本文范围内；示例值一律使用占位符：
> `<provider-id>`、`<worker-host>`、`<grape-domain>`、`<cube-endpoint>`、
> `<credential-id>`。

---

## 1. 目标与范围

Grape 的沙箱能力由两类沙箱平台提供接入（下称"平台"）。设计目标是：

1. **控制面与执行面分离**：控制面（mgmt）只做编排与记账，所有调用沙箱平台的动作
   都由 Worker 主动拉取任务后执行；控制面不保存"控制面可达的沙箱地址"作为执行路径。
2. **契约可演进**：执行面从"控制面直连"改为"Worker pull"时，不破坏已发布的状态码
   与字段名，异步化信息一律用 additive 字段表达。
3. **状态可观测**：Worker 在线状态、执行器状态、LLM 资格、任务结果四层分开表达，
   不把"读不到"表达成"没有"，也不把"待部署"表达成"已验收"。
4. **数据可运维**：job 队列、事件表、scan 台账都有明确的保留期、清理与归档策略。

非目标：不在本文定义沙箱平台自身的接口细节；不在控制面提供任何"平台直连兜底"分支。

## 2. 角色与术语

| 术语 | 含义 |
|---|---|
| mgmt（控制面） | 平台服务。负责入队 job、读 job 结果与台账、对外提供 API 与 UI |
| Worker（执行面） | 部署在沙箱平台侧或可访问平台的进程。负责 claim job、执行、回报 |
| Provider | 一个沙箱平台的接入配置（地址、凭据、命名），用 `<provider-id>` 标识 |
| 模板 | 平台侧模板在控制面的登记行，带审核状态与探测状态 |
| 沙箱 | 由模板实例化出的运行环境，台账中记录归属、状态与代次 |
| job | 一次待执行的平台操作（scan/check_template/probe/health/observe/kill/cleanup/validate_cred） |

---

## 10.22 Worker Pull 执行模型（唯一权威）

**本设计的所有沙箱平台操作都由 Worker 主动拉取任务并执行，控制面不直连沙箱 API。**
这是唯一执行模型，不存在"控制面后台执行 / 自动 fallback"的隐藏分支。

### 10.22.0 执行面唯一性与口径

```text
执行面：唯一执行面 = Worker pull。mgmt 只入队 job、读 job 结果/台账。
  - scan / check_template / kill_sandbox / probe / health / observe / cleanup 全部由
    Worker claim 执行；任何入口都不回落控制面。无在线 Worker 时 probe/observe/kill 等
    执行器闸入口仍 409（NO_*_EXECUTOR）；已发布 settings scan/check 与管理台 scan 按
    向前兼容软入队（200/202 + status=queued + reason；settings 能力不匹配仍 409）。
  - 执行器选择开关（worker/mgmt/auto 三态、"仅 Worker 管理模式"开关）已删除，
    不存在可切回控制面直连的配置项。
  - settings 入口（scan/check_template）语义是"入队 + 有界等待（默认 5s）Worker 回执"；
  admin 内部入口（scan-templates / kill_sandbox）是"入队即返回 200 + status=queued +
  worker_job_id"，请求线程零等待（管理台接口 P95 要求），收敛由 Worker 回执触发、前端按 job_id 轮询。
    这里的"界"是**请求内等待上界** `WORKER_SYNC_REPLY_WAIT_SEC`（已发布 settings 端点
    默认 5s；管理台内部入口显式 0 = 不等待），与 job 自身超时
    （`WORKER_SCAN_TIMEOUT_SEC` 等）解耦：上界内拿到回执 → 200 + 结果；
    上界到点仍未回执 → 200 + additive `status=queued` + `reason=WORKER_REPLY_PENDING`
    （job 继续在队列/租约里跑，前端按 `worker_job_id` 轮询），**不再用 503/504 表达慢 Worker**；
    无执行器：probe/observe/kill 等仍 409（`NO_*_EXECUTOR`）；scan 等软入队路径回
    200/202 + `status=queued` + `reason`，不静默直连。

DevBox 凭据校验也走 worker-pull（延迟校验）：
  DevBox 凭据签发只加密落库，Provider validation_status=pending（enabled 保留 1），
  立即入队 validate_cred（payload 只含 provider_id / credential_id，不含明文 key）。
  Worker claim 后调平台只读接口列举模板，回报 ok/invalid；服务端推进
  pending → valid（enabled/ready）或 invalid（保持 disabled、尽力回收旧凭据、
  写审计）。无在线 Worker 时 job 保持 queued、Provider 保持 pending，不直连、
  不伪造成功。pending/validating/invalid 的 Provider 只允许 validate_cred job，
  任务派发与 probe/kill/scan 一律不领取（effective_state=blocked_*）。
  Cube 等非 DevBox 全局 Provider 不做强制延迟校验（保持既有口径）：管理 key 加密
  落库后即启用（validation_status 为空，展示为 unknown）；凭据可用性由 Worker 的
  probe/health/scan 等作业回执暴露，失败时按对应作业错误上报，不在创建时阻塞为
  pending。新增校验闸门只覆盖 DevBox 签发与 DevBox 接入配置变更路径。
  控制面侧 get_adapter/create_sandbox/kill_sandbox/list_templates 的直连调用为 0，
  由静态回归用例守护（白名单为空）。

心跳/租约（唯一来源 `src/kernel/worker_job_contract.py`）：
  WORKER_HEARTBEAT_SEC=120；claim 租约 = 5×心跳 = 600s
  （WORKER_CLAIM_LEASE_SEC / timeout_s 可覆盖，clamp 30..3600）。

claim 契约（POST /api/runtime/probe-jobs/claim）：
  body: {"limit": 1..100, "timeout_s", "platforms": [...], "worker_version",
         "capabilities": {"job_types": [...]}}
  resp: {"job", "jobs", "executor":"worker", "limit", "timeout_s",
         "allowed_job_types", "reason"}
  能力协商：未声明 capabilities 的老 Worker 只拿历史类型（probe/health/scan/
  observe/cleanup）；check_template/kill_sandbox 必须显式声明且 worker_version
  非空，否则不投递（不是 claim 后判失败）。
  claim 资格：Specification 组合（ProviderEnabled / PlatformValidation /
  WorkerCapability / TemplateReady），实现在 `claim_eligibility.py`；模板 READY
  是入队期约束，claim 不重复筛模板行（check_template 的职责正是校验 draft/
  disabled/retired 模板）。
cleanup 开关：默认开启（Worker job）；显式 WORKER_CLEANUP_JOB_ENABLED=0/false 才关；
  无绑定 Worker 时跳过入队。
```

#### 凭据来源与校验分层（通用抽象 / 各平台分开实现）

**不变式**：唯一执行面 = Worker pull；控制面只解析来源、置 pending、入队、落库回报；
禁止调平台"列举模板 / 建箱 / 杀箱"接口、禁止同步校验、禁止无 Worker 时自行兜底。
各平台的凭据与校验实现必须分开，不共享平台 API 细节。

**分层**：通用层（`CredentialSourceResolver` / `CredentialRef` / `validate_cred` 契约 /
pending-valid-invalid-unknown 状态机 / missing 分类）不 import 平台实现；平台实现各自
负责凭据读取、AK/SK 与临时凭据换发、endpoint 解析以及"列举模板"执行器。

**配置入口**：

| scope | 凭据真源 | 用户可见入口 | 手工 API key |
|---|---|---|---|
| global | `provider.api_key_enc`（管理员配置，加密落库） | 管理台 Workers → Provider 表单 | 有，仅管理员/仅 global |
| personal | AK/SK → 换发平台凭据，落 `runtime_credentials` 并关联 Provider | General Settings → 云平台 AK/SK | 无 |
| repo | repo 级换发优先，无则回落 personal，仍无则换发到 repo scope | General Settings → 云平台 AK/SK（选 repo） | 无 |

**硬约束**：personal/repo 禁止手填 API Key，只能 AK/SK 换发；后端对无换发档案的
`platform_api_key` 直接 400 `DEVBOX_MANUAL_KEY_FORBIDDEN`；自动换发路径以内部来源标记
不受影响；自动 Provider 的 `api_key` 不允许 PUT 覆盖（`DEVBOX_RELAY_KEY_IMMUTABLE`）。
用户唯一可填的是 AK/SK。

**Scope 状态机**：

| 探测结果 | personal / repo | global |
|---|---|---|
| 无 credential/key | 有 AK/SK + 换发能力 → 换发（签发 + 落库 + pending + 入队）；否则 `aksk_missing` / `relay_unavailable` | `api_key_missing`，禁止 AK/SK 换发，报管理员 |
| valid | 复用；revalidate → 409 `already_valid` | 复用 |
| pending/validating | 只入队 `validate_cred`，不换发 | 只入队探测 |
| invalid | 先回收旧凭据 → 签发新凭据 → 落库 → pending + 入队 | 不换发；409 + `admin_action_required` |
| 旧凭据回收失败 | 409 `reissue_requires_revoke`，不签发 | 不适用 |
| 签发失败 | 保留旧凭据并置 invalid + `validation_error` + 审计 | 不适用 |

**解析优先级**：显式 `credential_id` > repo（scope=repo + repo_key）> personal
（scope=personal + owner_id）>（allow_exchange 且无可用 key/旧 key invalid 时）AK/SK
换发（仅 personal/repo）> 明确错误。

**换发限额与幂等**：每 owner+scope 只允许一枚自动换发凭据；先回收再换发；同一
provider+owner+scope 同时只允许一个流程（进程内锁 + meta `in_progress` 120s 租约）；
冷却 60s、每 owner+scope 3 次/小时，超限 409 + 审计；签发失败保留旧凭据与 invalid
态，新凭据建成前不删旧台账；global 不换发、不占用户配额。

### 10.22.1 流程

```text
mgmt                           Worker（集群内/外）
  |  enqueue job (queued)             |
  |  job_type + payload_json          |
  |                                  |  POST /api/runtime/probe-jobs/claim
  |  claim: queued -> running         |  （按 credential 绑定的 provider / platform 过滤）
  |  lease_until = now + TTL          |
  |                                  |  execute（adapter -> 平台）
  |                                  |  heartbeat（续租）
  |  report: running -> succeeded/    |  POST /probe-jobs/{id}/result
  |          failed                   |
  |                                  |
  |  UI/API 读 DB 结果                 |
```

### 10.22.2 任务类型与参数

```text
job_type          payload_json                     说明
probe             template_ref（模板表）            建箱 + 引擎探测 + kill
validate_cred     {provider_id, credential_id}    凭据只读校验（列举模板；无明文 key；
                                                  pending/invalid Provider 唯一可领取类型）
check_template    {template_id}                   平台模板存在性校验
kill_sandbox      {sandbox_id}                    单箱强杀
health            {}                              provider 连通性
scan              {}                              拉取平台模板并登记
observe           {}                              平台箱状态回观测
cleanup           {}                              清理遗留 probe 箱
```

禁止把业务参数塞进 `template_ref`；新参数一律进 `payload_json`。

### 10.22.3 网络与边界

```text
Worker -> 平台：集群内走内网负载均衡/NodePort，集群外走平台对外入口
mgmt   -> 平台：不存在这条调用链
```

因此控制面不需要、也不允许保存"控制面可达的沙箱地址"作为执行路径。Provider 的
endpoint 只被 Worker 消费，形如 `<cube-endpoint>`；任何控制面直连路径不得恢复。

### 10.22.4 失败与并发语义

```text
claim 限流：返回 {"job": null, "rate_limited": true}，不是 429 错误
租约过期：下一轮 claim 回收为 queued 重试
重复领取：DB 行锁 + 同 provider 互斥
回报身份：claim_credential_id 必须匹配，否则 403
未知 job_type：失败并留错误，不静默当 probe 执行
```

### 10.22.6 契约与响应口径

本节是"控制面直连 → Worker pull"这个执行面变更的对外口径总表。原则只有一条：
**只改执行面，不改已发布的状态码与字段名**；异步化信息一律用 additive 字段表达，
不把 200 改 202、不把旧字段删成 409。

#### 状态码与字段口径

| 端点 | 无在线 Worker 时 | 新增字段 | 既有字段 |
|---|---|---|---|
| `POST /api/settings/sandbox-providers/{id}/scan-templates` | **200** + `status=queued` + `reason=NO_SCAN_EXECUTOR`（job 留队列等 Worker 上线 claim，不是 409） | `status` / `worker_job_id`（`job_id` 同值） | 全部照旧；Worker 在线时最多等 `reply_wait_sec`（默认 5s），超界回 200 + `status=queued` + `reason=WORKER_REPLY_PENDING` |
| `POST /api/settings/sandbox-templates/{id}/check` | **200** + `status=queued` + `reason=NO_TEMPLATE_CHECK_EXECUTOR` | `status` / `worker_job_id` / `job_id` | 全部照旧；同步等待同样受 `reply_wait_sec` 上界约束，超界 `status=queued` + `reason=WORKER_REPLY_PENDING` |
| `POST /api/devbox/credentials` | 状态码保持 **200**（不改 202），存凭据 + pending + 入队 `validate_cred` | `job_id` / `status`（与 `validation_job_id` / `validation_status` 同源） | `templates_detected` |
| `POST /api/devbox/credentials/revalidate` | 状态码保持 **200** | `job_id` / `status` | `source` / `scope` 等 |

`templates_detected` 的口径：**字段名与类型不删（`integer`），值恒为 `0`**，OpenAPI 标
`deprecated: true`，计划在下一个不兼容版本移除；新调用方读 `job_id` /
`validation_status`。这样旧调用方拿到的一定是 int，不会因为"字段还在但类型变了"二次
break。

`revalidate` 的可选 body：`{"provider_id": "<provider-id>", "credential_id":
<credential-id>}`，允许管理台对任意 Provider 用其已绑定凭据重新入队校验，不需要
AK/SK、不换发（global 的唯一可行路径）。引用悬空/无 key → 409 + reason
（`credential_missing` / `api_key_missing`），并把 Provider 置 invalid（enabled 不变、
不阻断既有任务）；已 valid 或已有 running 校验 job → 409；global 上次 invalid 时响应
带 `admin_action_required=true`。

#### 错误码分层：已发布端点 vs 管理台内部入口

先分清两层入口，避免把内部异步语义套到已发布契约上：

| 层 | 入口 | 无在线 Worker 时 | 依据 |
|---|---|---|---|
| **已发布对外契约** | `/api/settings/...scan-templates`、`/api/settings/...check`、`/api/devbox/credentials` | **200** + `status=queued` + `reason`（job 留队列等 Worker claim） | 已发布状态码/字段不可 break |
| 已发布对外契约 | `/api/runtime/tasks/{id}/cancel`、`.../converge-event` | 保持既有语义（跨账号/不存在不新增归属校验，兼容 2.3.0） | 兼容期保留旧 200，安全整改另单跟踪 |
| 管理台内部异步入口 | `/api/admin/global-workers/.../scan-templates`（**200**）、`.../scan-jobs`（保留既有 **202** 状态码声明） | `status=queued` + additive `reason`（`NO_SCAN_EXECUTOR` / `NO_MATCHING_CAPABILITY`）；已有 queued/running 复用到同一 job | #7887：向前兼容，不再因无在线 Worker/能力暂不匹配返回 409；scan-jobs 的 202 是既有内部契约、调用方只读 `job_id`/`status`；仍只由 Worker claim 执行 |
| 管理台内部异步入口 | `/api/admin/global-workers/.../probe-jobs` | 无执行器 **409** + `error_group=WORKER_OFFLINE`；已入队 **202** | probe 仍走原有能力门禁 |

已发布 settings 端点只在**能力不匹配**（在线 Worker 无该平台能力，属不可执行错误）时
返回 409，且带稳定 `error_code=NO_MATCHING_CAPABILITY`（**不带** `error_group`——不是
离线），调用方据此升级 Worker，而不是重试或换入口。

下表 409 形状仅适用于**管理台内部 probe 入口**（scan 已改为软入队，见 #7887 说明）：入队前过同一执行器闸，`code` 保留入口细分码，
并统一携带 `error_group=WORKER_OFFLINE`，前端/CLI 只需按 group 归类，不必枚举入口：

| HTTP | error_code（入口细分） | error_group | 触发条件 | 前端/调用方动作 |
|---|---|---|---|---|
| ~~409~~ → **200 / 202 queued** | `reason=NO_SCAN_EXECUTOR` | — | 管理台 scan：Provider 无在线 Worker（#7887 兼容软入队；scan-templates 200、scan-jobs 保留 202） | 提示“已入队，等待可用 Worker”，不再置灰按钮/提示不可执行 |
| 409 | `NO_TEMPLATE_CHECK_EXECUTOR` | `WORKER_OFFLINE` | 模板校验：无在线 Worker | 同上 |
| 409 | `NO_PROBE_EXECUTOR` | `WORKER_OFFLINE` | Probe：无在线 Worker | 同上 |
| 409（probe） / **200 / 202 queued**（scan，`reason=NO_MATCHING_CAPABILITY`） | `NO_MATCHING_CAPABILITY` | 不带（能力不匹配，非离线） | 在线 Worker 无该平台能力 | probe 提示"Worker 不支持该平台"；scan 已入队等待能力匹配的 Worker/升级 Worker |
| 409 | `PROVIDER_NOT_FOUND` / `TEMPLATE_NOT_FOUND` | — | 资源不存在 | 刷新列表 |
| 202 | —（`job_id` + `status`） | — | 已入队 | 轮询 job，不阻塞请求 |

响应体形状（409）：

```json
{"code": "NO_PROBE_EXECUTOR", "error_code": "NO_PROBE_EXECUTOR",
 "error_group": "WORKER_OFFLINE", "http_status": 409,
 "executor_count": 0, "executor_state": "none", "executor_mode": "worker",
 "message": "no online Worker bound to this provider; probe is Worker-pull only"}
```

#### cancel / converge 兼容期语义

- `runtime_task_cancel` / `runtime_task_converge_event` 在 2.3.1 兼容期**保持已发布
  2.3.0 的响应语义**：只校验任务行存在，存在即执行并返回 200；跨账号调用不新增
  404 分支，避免把已发布开放接口变成破坏性契约变更。
- 任务行不存在时仍返回 404（取消/收敛均保持既有错误语义）。
- 跨账号归属校验属于安全整改项，另行跟踪；在安全整改落地前不静默改变对外契约。

响应体结构可能不同（归属拒绝是字符串 `detail`；路由内瞬态删除是
`{"code":404,"message":"任务不存在"}`；takeover-context 是结构化 404 文案），但状态码
相同——调用方只能按 404 分支，不能解析 message 或假设固定 JSON 结构。

**迁移规则**：

1. `2xx` = 操作已执行；`404` = **终态不可操作**（不存在或无权）。不要重试、不要换
   `task_id` 重放、不要当 5xx 重试。
2. 前端把 404 映射为"任务不可用/请刷新列表"，而不是"网络失败"；404 与 403 分开：
   本族普通用户端点不返回 403（worker runtime 读守卫的 403 属另一族）。
3. 需要区分"不存在"与"无权限"时读服务端指标或核对任务台账，不要从响应体猜测。
4. 依赖"取消一定成功"的编排：先 `GET /tasks/{id}/status` 判可见性再 cancel；收到 404
   即认为任务不在本账号上下文。

#### 状态矩阵：Worker 行与 Provider 行的字段来源

`GET /admin/global-workers` 同时返回 Provider 聚合行与 Worker 行；同名字段按**行类型**
各自派生，不得互相覆盖（实现：`executor_precheck.provider_status_fields` 只管 Provider
行，`executor_precheck.worker_row_status_fields` 只管 Worker 行）。

| 行 / 场景 | worker_state | executor_state | worker_available | effective_state | reason |
|---|---|---|---|---|---|
| Provider（有在线 Worker） | online | available / busy / capability_mismatch | true | available；系统 LLM 缺失 → blocked_no_llm；凭据 pending/invalid → blocked_* | 对应有效原因 |
| Provider（无在线 Worker） | offline | none | false | blocked_no_worker | NO_EXECUTOR |
| Provider（runtime 读失败） | unknown | unknown | false | unknown | EXECUTOR_UNKNOWN |
| Worker：在线 | online | available / capability_mismatch | true / false（能力不匹配） | available（**不因系统 LLM 缺失变 blocked_no_llm**）；凭据 pending/invalid → blocked_* | "" / 对应原因 |
| Worker：offline / 心跳过期 | offline | none | false | blocked_no_worker | NO_EXECUTOR |
| Worker：悬空映射（凭据已删） | missing | none | false | blocked_no_worker | NO_EXECUTOR |
| Worker：runtime 读失败 | unknown | unknown | false | unknown | EXECUTOR_UNKNOWN |

字段来源：

- **Worker 行**：`worker_state` / `executor_state` / `worker_available` 只看该 Worker 自己
  的 `runtime_credentials.status` + `last_seen_at` 心跳窗口（`WORKER_HEARTBEAT_SEC`）与
  平台能力；`effective_state` / `reason` 在 offline/missing/unknown 时由 Worker 自身决定
  （`blocked_no_worker` / `unknown`），在线时受本 Provider 凭据校验闸约束。系统 LLM 是
  **Provider/执行面维度**，不决定 Worker 行可用性，因此在线 Worker 行不继承
  `blocked_no_llm`。
- **Provider 行**：`worker_state` / `executor_state` / `worker_available` 是全部绑定
  Worker 的聚合（心跳窗口 + 能力匹配 + 忙闲）；`llm_state` / `effective_state` / `reason`
  是 Provider 维度，系统 LLM 缺失即 `blocked_no_llm` / `LLM_NOT_CONFIGURED`。
- **claim 资格**仍以 Provider 行的 `effective_state=available` 为准；Worker 行描述该
  Worker 自身在/离线与执行就绪度，不是派发闸门。
- **WebUI 徽标**：`workerStatusView()` / `workerDimLabel()` 只读 Worker 行的
  `worker_state`（online/offline/missing/unknown），语义即"该 Worker 在/离线"；
  `effective_state` 只在 tooltip/详情展示。前端无需按 Provider 聚合状态改画法。

### 10.22.7 数据保留、分区与归档

```text
事件表 grape_t_sandbox_worker_job_events
  purge: purge_sandbox_worker_job_events(retention_days=30)
  触发: 扫描/维护流程调用，默认保留 30 天（下限 1）
  分区：当前数据量不需要；超过运维阈值再按 created_at 做月分区/归档

scan 台账 grape_t_sandbox_scan_jobs
  purge: purge_sandbox_scan_jobs(retention_days)
  取值顺序: SCAN_JOB_RETENTION_DAYS → PROBE_EVENT_RETENTION_DAYS → 缺省 30
  触发: 同一 1h 节流维护循环（probe-jobs 列表）+ scan 状态轮询（过期判定）
  范围: 只删终态 succeeded/failed；queued/running 先由过期判定置 failed
  待决策: 需要 scan 台账行增长速率/月与可回溯天数实测（当前沿用同一 30 天保留口径）
```

**分区与归档策略**（与保留期解耦，按数据量门槛触发）：

1. 默认单表保留全量行，仅按保留期 purge，不做分区——避免在数据量不足时引入分区维护
   成本。
2. 当单表行数或占用达到运维阈值（由部署方按库容量设定，经验值是"purge 后仍有千万级
   行"或"单表占用超过库容量 20%"），改为按 `created_at` 月分区：purge 从 `DELETE` 变成
   `DROP PARTITION`，成本从 O(行数) 降到 O(1)。
3. 需要更长可回溯期时，分区数据先归档到对象存储（冷存储），再 drop 分区；归档任务与
   保留期 purge 共用同一个节流维护循环，避免两套清理互相打架。
4. 保留期只用 env 调，不改代码：实测完成后只改 env 并回填 §10.22.13 的"实测状态"。

### 10.22.8 管理员强杀后的状态收敛

**一致性目标：平台侧箱已删除（或平台确认不存在）后，控制面台账与关联任务必须在同一
次 kill 的 Worker 回执落台账后收敛到终态（请求线程不等待）；后台 sweeper 只作兜底，不再是主路径。**

为什么必须收敛（不是仅平台删掉）：`kill_sandbox` 只证明平台侧销毁成功。若控制面不跟着写，台账
仍是 `running`、任务仍是 `running`，列表/容量/吊销门禁继续把死箱当活箱，只能等
sweeper 的 120s desync 宽限 + 15min 轮询才恢复——这正是"平台已删、控制面不收敛"的
缺口。

**时序（代码路径）**：

```text
admin POST /api/admin/global-workers/{provider_id}/sandboxes/{sandbox_id}/kill
  -> mgmt.sandbox_providers.admin_global_sandbox_kill
       1. _require_global_provider(provider_id)                  非全局 Provider -> 404
       2. provider_executor_snapshots(...)                       无在线执行器 -> 409（原分支）
       3. runtime.public.cloud_sandbox_kill_target(sandbox_id)    台账不存在/归属不一致 -> 404，且不入队
       4. mgmt.public.run_sandbox_worker_job("kill_sandbox", pending_on_timeout=True,
          reply_wait_sec=0)                                       入队即返回，请求线程零等待
  -> 200 + status=queued + reason=WORKER_REPLY_PENDING + worker_job_id
     （sandbox_state/task_state 为空；前端按 worker_job_id 轮询）
  -> Worker claim -> adapter.kill_sandbox -> report {"status":"killed"}
  -> mgmt 收到 Worker 回执后触发收敛原语（runtime 域）：
       - 沙箱台账：state='killed'、terminal_reason='worker_kill_succeeded'、
         tombstone_at / last_refresh_at / observed_at=now、desired_state='killed'、
         generation+1（压制迟到旧代次）
       - 关联任务（dispatched/running）：status='failed', exit_code=-1, completed_at=now,
         errors/result_text 记录"admin killed sandbox <id> (reason=supplied, actor=worker)"
  -> Worker 回执 kill_failed/failed 时不写 killed，台账落 kill_failed 交孤儿清扫重试
```

**幂等 / 失败语义**：

```text
台账 running + 任务 running        -> 两者都收敛；already=false
台账已 killed + 任务已终态          -> 不写；already=true（幂等）
台账已 killed + 任务仍 running       -> 只收敛任务；already=false（仍有写命中）
无 task_id / 任务行不存在            -> 只收敛台账
sandbox_id 不在台账                 -> status=not_found（mgmt 预检 404 且不建 job）
台账 provider_id 与 URL provider 不一致 -> mgmt 预检 404，不建 job（防止跨 provider 写终态）
Worker 回报 non-killed              -> 不调用收敛；台账落 kill_failed，交孤儿清扫重试
收敛原语抛异常                      -> report 侧 job 转失败重试通道（幂等重放，不落 succeeded）
```

并发：两条写都用条件 UPDATE（台账 `state<>'killed'`、任务 `status IN (...)`），重复/
并发调用只有一条命中；命中 0 行即幂等返回。旧库缺少可选列时由列探测后跳过，不因可选
列缺失失败。

**边界与兜底**：

```text
域边界：控制面不直查/直写其他域的表；收敛只在拥有该表的域内用该域自己的库完成。
状态机：任务收敛为 failed（与 sweeper 的写入口径一致），只动 dispatched/running；
        queued / pending_self_report / 已终态不改写，避免误杀待重新调度或仍在自报的任务。
sweeper：sandbox_orphan_sweep 保留（120s 宽限 + 15min 轮询），只处理漏网/历史行/
         进程崩溃等"收敛未执行"情况；admin kill 主路径不再依赖它。
可观测：收敛 applied / already 各留一行 log.info；收敛异常由 report job 失败重试暴露。
```

收敛原语是幂等原语，不是强事务：最终一致 + 补偿。若进程在平台 kill 之后崩溃，sweeper
仍会把台账/任务收敛到同一终态。反过来说，**平台箱已删但控制面状态必须收敛**是硬约束：
不允许出现"平台已无此箱、台账仍 running、任务仍 running"的持久窗口。

### 10.22.12 兼容性与弃用

本节是本特性对外契约的**单一兼容/弃用说明**：状态码、字段弃用、错误码、404 语义、
版本时间线。契约机器可读登记在 `contracts/required_operations.json` 的
`breaking_changes.changes`，并随 `/openapi.json` 根 `x-changelog.breaking` 透出。

#### 契约变更表

| # | 端点 / 字段 | 变更前 | 变更后 | 兼容策略 |
|---|---|---|---|---|
| A | `POST /api/devbox/credentials` 状态码 | 200（同步探活后返回） | **200**（存凭据 + pending + 入队 `validate_cred`，异步结果只用 additive `job_id`/`status` 表达） | 状态码分支不变（仍是 200）；需结果者轮询 `credentials/status` 的 `validation_status` |
| A | `POST /api/devbox/credentials` → `templates_detected` | present（同步模板探测结果） | **deprecated，恒返回 `0`（int，类型不变）** | 字段名/类型不删（不二次 break），OpenAPI 标 `deprecated: true`；下一个不兼容版本移除 |
| B | 同上 → `job_id` / `status` | 不存在 | additive：`job_id`（=`validation_job_id`）/ `status`（`queued`/`running`/…） | 纯新增字段，旧字段全保留 |
| C | `POST /settings/sandbox-providers/{id}/scan-templates` | 控制面直连平台列举模板（同步） | Worker pull `scan` job；**始终 200**：无在线 Worker → 200 + `status=queued` + `reason=NO_SCAN_EXECUTOR` | 只增 additive `job_id`/`worker_job_id`/`status`/`reason`；409 仅用于能力不匹配（`NO_MATCHING_CAPABILITY`） |
| C | `POST /settings/sandbox-templates/{id}/check` | 控制面建箱 + kill（同步） | Worker `check_template` job；**始终 200**：无在线 Worker → 200 + `status=queued` + `reason=NO_TEMPLATE_CHECK_EXECUTOR` | 同上；不在控制面回落直连 |
| C | `/api/admin/global-workers/{id}/.../scan-jobs` | 控制面直连 / 无执行器 409 | **202**（既有路由声明保留；scan-templates 为 200）+ `status=queued` + additive `reason`（无在线 Worker 或能力不匹配也软入队；同 Provider 已有 queued/running 复用原 job） | #7887：管理台 scan 与已发布 settings 对齐为向前兼容（状态码仅 scan-templates 保持 200）；仍只由 Worker claim 执行，mgmt 不回落 adapter |
| C | `/api/admin/global-workers/{id}/.../probe-jobs` | 控制面直连探活 | **管理台内部入口（未进已发布快照）**：Worker `probe` job；无执行器 → 409，已入队 → 202 | 内部契约保留 409/202（前端按状态码分支） |
| D | `POST /api/runtime/tasks/{task_id}/cancel` | 只校验任务行存在：跨账号 200 并把他人任务置 cancelled | 兼容期**保持旧语义不变**（存在即 200 取消）；安全归属校验另单跟踪 | 不新增 404，不在 2.3.1rc1 内破坏已发布契约 |
| D | `POST /api/runtime/tasks/{task_id}/converge-event` | 只校验任务行存在：跨账号 200 可收敛他人事件 | 兼容期**保持旧语义不变**（存在即 200 收敛）；安全归属校验另单跟踪 | 同上 |

#### 版本时间线

```text
当前契约版本  200 + additive job_id/status（settings scan/check 与 devbox 均保持 200，
              不改 202）；templates_detected 保留但 deprecated、类型 int 恒 0；
              管理台内部 probe 409 带 error_group=WORKER_OFFLINE
              （管理台 scan 已软入队 queued+reason；已发布 settings 端点不再 409，仅能力不匹配例外）；
              cancel/converge 保持既有 200 语义（安全归属校验另单跟踪）
下一个不兼容版本  移除 templates_detected（届时按 breaking_changes 登记 + 契约版本递增）
```

共同前提：新 job_type（check_template/kill_sandbox/validate_cred）只投递给
显式声明 capability 且 worker_version 非空的 Worker；老 Worker 不会拿到不会执行的 job。
无 Worker 时端点仍返回成功（queued；已发布 settings/scan-templates 为 200，管理台 scan-jobs 保留 202），调用方按 status/reason 提示"等待 Worker 上线"，而不是
把 409 当契约分支。

文案纪律：personal/repo 不存在手工 API key UI/API；提示只能是 `aksk_missing` →
General Settings、凭据/配额/平台故障 → 管理员。

### 10.22.13a 部署前置条件：内网/HTTP Provider、存量绑定与 Worker 升级顺序（#7887）

- **内网 / HTTP 端点默认放宽（口径一致），保证存量部署服务正常**：`endpoint_guard` 默认策略
  统一为「http 与 https 均可、主机不限（内网/本机/公网都行）」，结构校验仍在（仅 http/https、
  必须带主机、禁止 userinfo、端口合法）；管理台写入、Worker 拉配置、建箱前校验与系统 LLM
  基准 URL / 健康检查全部同口径，存量内网 HTTP 部署（内网 Provider、内网 LLM 网关）
  升级重启即可用，**无需任何环境变量**。
  出站仍禁止重定向、超时封顶；`require_public=True` / `assert_public_host` 保留为显式严格
  选项但默认不启用。历史变量 `GRAPE_ALLOW_INSECURE_HTTP`、
  `GRAPE_ALLOW_PRIVATE_PROVIDER_ENDPOINT` 保留兼容，已不再必需；`RUNTIME_CA_BUNDLE` 仍用于
  私有 CA（HTTPS 自签/内网 CA）。
- **存量 Provider 绑定回填（向前兼容）**：升级迁移会为 `runtime_credential_id > 0` 的旧
  Provider 幂等补一行 `role=primary` 绑定到 `grape_t_sandbox_provider_workers`（SQLite/MySQL
  均用各自 `INSERT OR IGNORE`，不覆盖已有绑定，不改旧 `runtime_credential_id` 字段语义）。
  迁移版本号为 **202612250001**（由 202612240004 改号，避免与 dev 分支 issue #7799 的
  202612240004 撞号导致迁移被跳过）。
  旧库缺表/缺列时按启动迁移建表补列，不要求先升级 Worker；旧 Worker 仍通过原凭据匹配路径
  工作。新绑定行只用于承载能力/版本上报，Worker 上报能力前保持空值，管理台按“未知/待上报”
  处理，不误判为离线。
  - **共享凭据脏数据不阻断启动**：若存量库存在多个 Provider 共用同一
    `runtime_credential_id`（`provider_workers.credential_id` 唯一约束只能保留一条绑定），
    回填与 `202612250001 post_check` 对该凭据的 Provider 记 `ERROR` 日志（含 credential_id）
    并跳过，不抛错、不阻断迁移盖章与服务启动；其它原因造成的真实缺绑定行仍抛错。
    但共享组至少要有组内 Provider 的归属绑定：若组内一条归属绑定都没有（例如唯一绑定行
    被组外 Provider 占用），回填/`post_check` 单独校验并抛错，不静默放行。
    上线前建议预检：
    `SELECT runtime_credential_id, COUNT(*) FROM grape_t_sandbox_provider_config WHERE COALESCE(runtime_credential_id,0)>0 GROUP BY runtime_credential_id HAVING COUNT(*)>1;`
    有结果先人工清理再升级；若迁移已盖章，清数据不会自动重跑该版本，需通过管理台重新绑定
    或新增补跑迁移。
- **Worker 升级顺序**：新 `job_type`（如 DevBox 首次 claim 入队的 `validate_cred`、新
  `kill_sandbox`/`check_template`）只投递给声明对应 capability 且 `worker_version` 非空的
  Worker；**老 Worker 不会 claim 不会执行的 job，旧有 Worker 逻辑保持可运行**。开启
  DevBox 异步校验或使用新扫描/kill/check 前，先升级至少一个支持对应 capability 的 Worker；
  在旧 Worker 仍在线期间，新 job 留在队列等待，管理台 scan 按 `queued + reason` 提示
  （不把能力不匹配当成 409 失败；已发布 settings scan/check 对能力不匹配仍按既有契约 409）。
  若需保留旧 Worker 只跑旧 job，不要批量替换其运行包与 systemd
  配置；升级前先用只读方式确认 `worker_version`/capability 上报。
- **内网 HTTP 控制面下的 Worker 自升级**：pull worker 自升级下载安装脚本的信任闸默认仍
  只接受 HTTPS；但 Worker 已把控制面地址显式配置为 `http://` 的既有部署继续允许走 HTTP
  （向后兼容，无需新增环境变量）。HTTPS 控制面不会因为 URL 变成 HTTP 而放行；也可用平台
  已有的 `GRAPE_ALLOW_INSECURE_HTTP=1` 显式放行（与内网 Provider 共用同一变量；Provider 端点
  默认放宽后该开关非必需，不新增第二个变量）。建议同时配置 `GRAPE_PULL_WORKER_SHA256` 校验
  脚本完整性。普通 Worker 的
  自动升级下载路径不变，旧 Worker 不受影响。
- **管理台 401 / 403 语义分离**：401（会话过期）才清空 Provider/Worker 列表、停止轮询并
  引导重新登录；403（权限不足）不清空已加载数据、不引导重登，仅展示错误文案（重登解决
  不了权限问题，避免误清数据）。共享 helper `isAdminAuthError` 只判定 401，
  `isAdminForbiddenError` 判定 403。
- **发布说明（调用方兼容）**：管理台内部 `POST .../scan-templates`（200）与
  `POST .../scan-jobs`（202）无在线 Worker 时返回 `status=queued + reason`，不再返回 409；
  外部脚本/监控若以 409 判断无 Worker 需改为读 `status/reason`。已发布 settings 端点保持
  既有 200/202 契约。审计 `event_type` 由统一 `admin_config_saved` 拆为真实动作码，
  审计查询 API 对旧值 `admin_config_saved` 自动展开历史+新动作，接口/看板无需改；直接
  查库的 BI 需把条件改为新动作码集合（或 `IN (...)` 覆盖历史别名），旧值不再写入新记录。

### 10.22.13 数值来源与调优

下列数值全部"默认值 + env 可配"，默认值按五源逐值标注：**a) 已有业务要求 /
b) 标准或厂商文档 / c) 项目内既有同口径常量 / d) 实测数据 / e) 四源均未命中 →
保留默认值 + 代码注释"初始保守值，待实测"并登记于本表**。解析口径统一走
`src/kernel/env_values.env_int`（浮点用 `env_float`）：

- env 未设置 / 空白 / 非法（非整数、非浮点、非有限）→ 回落默认，不抛异常；
- 低于下限 → 夹紧到下限（不静默接受 0/负数）；
- 常量分两类：新增常量是文档默认值（对外 import 面，不随 env 变化）；既有超时常量
  仍保留 import 时快照（如 `WORKER_SCAN_TIMEOUT_SEC`，兼容按名 import）。两类都有对应
  的 `*_sec()` / `*_days()` / `*_heartbeats()` / `*_schedule()` 调用时解析版，调用点已走
  函数——改 env 即生效，无需改代码、无需重启；
- 实测完成后**只改 env、不动代码**，实测数据与结论回填本表（`实测状态` 由「未测」
  改为「已测(p95=…)」并注明样本量与测量方法）。

| 值（常量） | 默认值 | 可配 env | 五源来源 | 实测状态 | 说明 / 待测项 |
|---|---|---|---|---|---|
| `SYSTEM_LLM_CONNECT_TIMEOUT_SEC` | 8s（下限 1s） | `SYSTEM_LLM_CONNECT_TIMEOUT_SEC` | e) 四源未命中 | <undecided: 见“需要的测量”> | 只影响管理台「测试连接」按钮最长阻塞；待测 LLM 建连 + 首 token p95（按 provider/region，≥100 次） |
| `WORKER_SCAN_TIMEOUT_SEC` | 120s（下限 5s） | `WORKER_SCAN_TIMEOUT_SEC` | e) 四源未命中 | <undecided: 见“需要的测量”> | 首扫端到端 p95（按平台/模板数量分档，≥50 次） |
| `WORKER_KILL_TIMEOUT_SEC` | 120s（下限 5s） | `WORKER_KILL_TIMEOUT_SEC` | e) 四源未命中 | <undecided: 见“需要的测量”> | kill 端到端 p95（≥50 次）；与 scan 共用同一等待窗口 |
| `SCAN_JOB_TIMEOUT_SEC` | 600s（夹紧到 ≥下限） | `SCAN_JOB_TIMEOUT_SEC` | c) 沿用 worker claim 租约 600s（`src/kernel/worker_job_contract.py`：5×120s 心跳） | 未测 | 最大 Provider（模板数 Top 1%）整轮扫描 p99×1.5（≥30 次） |
| `SCAN_JOB_TIMEOUT_FLOOR` | 60s（下限 5s） | `SCAN_JOB_TIMEOUT_FLOOR` | e) 四源未命中 | <undecided: 见“需要的测量”> | 回收硬地板；用首扫 p95 反向校验不得高于健康作业最短耗时 |
| `WORKER_CLAIM_LIMIT_MAX` | 100（下限 1） | `WORKER_CLAIM_LIMIT_MAX` | a) §10.22.0 的 claim 契约 body `limit: 1..100` | 未测 | 批量 claim 收益按 Worker 并发实测；契约上限不随 env 放大 |
| `WORKER_JOB_MAX_ATTEMPTS` | 5（下限 1） | `WORKER_JOB_MAX_ATTEMPTS` | c) 沿用既有口径：`src/domains/runtime/webhook_inbox.py:15`、`src/domains/runtime/im/outbox.py:42` 同为 5 次 | 未测 | 按 job_type 失败率分布校准；job 行仍可按行覆盖（上限 `WORKER_JOB_MAX_ATTEMPTS_MAX`，默认 20） |
| `WORKER_JOB_MAX_ATTEMPTS_MAX` | 20（下限 1） | `WORKER_JOB_MAX_ATTEMPTS_MAX` | e) 四源未命中 | <undecided: 需要 job 行尝试次数分布> | job 行覆盖的硬上限；调用时解析，用于 max_attempts_value() |
| `ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC` | 8s（下限 1） | `ENDPOINT_GUARD_DEFAULT_TIMEOUT_SEC` | e) 四源未命中（LLM 健康检查共用同一来源，不再单独定义） | <undecided: 见“需要的测量”> | 公网端点请求默认超时；clamp_timeout(None/<=0) 使用 |
| `ENDPOINT_GUARD_MAX_TIMEOUT_SEC` | 10s（下限 1） | `ENDPOINT_GUARD_MAX_TIMEOUT_SEC` | e) 四源未命中（LLM 健康检查共用同一上限，不重复定义常量） | <undecided: 见“需要的测量”> | 公网端点请求超时上限；clamp_timeout 在调用时读取 |
| `SANDBOX_ORIGIN_BACKFILL_BATCH` | 500（下限 1） | `SANDBOX_ORIGIN_BACKFILL_BATCH` | e) 四源未命中（仅历史回填批大小） | <undecided: 需要大表回填锁持有时间实测> | 分批回填每条 SELECT/UPDATE 的行数上限 |
| `PROVIDER_BINDING_PROMOTE_CHUNK` | 200（下限 1） | `PROVIDER_BINDING_PROMOTE_CHUNK` | b) SQLite 默认 999 参数上限留余量（200 对=400 参数） | <undecided: 需要批量回填耗时/锁持有时间实测> | 提升 primary 绑定的分片对数 |
| `SCAN_SOFT_QUEUE_BACKOFF_MS` | 3000,6000,15000,30000（ms，逐项 >0） | `globalThis.__GRAPE_SCAN_BACKOFF_MS`（逗号分隔整条覆盖） | e) 四源未命中 | <undecided: 见“需要的测量”> | 软入队 queued 轮询退避；待测 Worker 上线延迟分布后定档，非法项过滤后保留有效项、无有效项回落默认 |
| `WORKER_JOB_RETRY_BACKOFF_SEC` | 5,15,60,300（逐项下限 1） | `WORKER_JOB_RETRY_BACKOFF_SEC`（逗号分隔整条覆盖） | e) 四源未命中 | <undecided: 见“需要的测量”> | 失败后重试成功所需间隔分布 p95 定档；任一项非法 → 整条回落默认 |
| `WORKER_JOB_RETRY_BACKOFF_CAP_SEC` | 600（下限 1） | `WORKER_JOB_RETRY_BACKOFF_CAP_SEC` | e) 四源未命中 | <undecided: 见“需要的测量”> | 须 ≥ 序列末档，否则退避被截平 |
| `CLOUD_SANDBOX_DESYNC_GRACE_S` | 120s（下限夹紧到 `CLOUD_SANDBOX_DESYNC_GRACE_MIN_S`） | `CLOUD_SANDBOX_DESYNC_GRACE_S` | a) §10.22.8「sweeper 120s desync 宽限 + 15min 轮询」兜底口径 | 未测 | 收尾两跳（杀箱 → killed → complete）间隔 p95 |
| `CLOUD_SANDBOX_DESYNC_GRACE_MIN_S` | 30s（下限 1） | `CLOUD_SANDBOX_DESYNC_GRACE_MIN_S` | e) 四源未命中（防秒级误配的硬地板，非业务阈值） | <undecided: 见“需要的测量”> | 收尾两跳最短耗时分布 |
| `DEVBOX_REISSUE_COOLDOWN_SEC` | 60s（下限 1） | `DEVBOX_REISSUE_COOLDOWN_SEC` | a) §10.22.0 凭据分层「冷却 60s」 | 未测 | 连点/并发换发间隔分布 |
| `DEVBOX_REISSUE_MAX_PER_HOUR` | 3（下限 1） | `DEVBOX_REISSUE_MAX_PER_HOUR` | a) §10.22.0 凭据分层「每 owner+scope 3 次/小时」 | 未测 | 真实换发频次分布（含失败重试） |
| `DEVBOX_REISSUE_STALE_SEC` | 120s（下限 1） | `DEVBOX_REISSUE_STALE_SEC` | a) §10.22.0 凭据分层「meta `in_progress` 120s 租约」 | 未测 | 进程崩溃后状态位残留时长 |
| `DEVBOX_MINT_LOCK_TTL_SEC` | 180s（下限 1） | `DEVBOX_MINT_LOCK_TTL_SEC` | e) 四源未命中（推导：relay 外呼超时 30s × 6，覆盖回收 + 签发 + 落库三段往返） | <undecided: 见“需要的测量”> | 签发端到端耗时分布（含回收旧凭据） |
| `DEVBOX_MINT_LOCK_WAIT_SEC` | 45s（下限 1） | `DEVBOX_MINT_LOCK_WAIT_SEC` | e) 四源未命中（≥ 单次签发最坏 30s × 1.5） | <undecided: 见“需要的测量”> | 竞争等待命中率/排队分布 |
| `PROBE_EVENT_RETENTION_DAYS` | 30 天（下限 1） | `PROBE_EVENT_RETENTION_DAYS` | a) §10.22.7 数据保留「默认保留 30 天」 | 未测 | 台账行增长速率/月与可回溯天数 |
| `SCAN_JOB_RETENTION_DAYS` | 30 天（下限 1） | `SCAN_JOB_RETENTION_DAYS` | c) §10.22.7 同一保留期口径 | 未测 | 同上（scan 台账） |
| `WORKER_SYNC_REPLY_WAIT_SEC` | 5s（下限 0；0 = 不等待） | `WORKER_SYNC_REPLY_WAIT_SEC` | e) 四源未命中 → `<undecided>`：已发布 settings 端点默认有界等待 5s（「成功路径返回真实结果」），超界 additive queued；管理台内部入口显式 0（管理台入口 <200ms） | 未测 | Worker 回执 p95/p99 与前端可接受空白时长 |
| `BACKGROUND_MAX_TRACKED` | 256 | `BACKGROUND_MAX_TRACKED` | e) 初始保守值，待实测（仅句柄追踪上限，超限任务仍执行） | <undecided: 见“需要的测量”> | 后台任务并发峰值实测后定档 |
| `TEMPLATE_JOB_LOOKUP_LIMIT` | 500 | `TEMPLATE_JOB_LOOKUP_LIMIT` | e) 初始保守值，待实测（模板页签「最近一次 job」窗口） | <undecided: 见“需要的测量”> | 模板数分布与轮询窗口实测后定档 |
| `TEMPLATE_DELETE_CHUNK` | 500 | `TEMPLATE_DELETE_CHUNK` | b) 引擎约束派生（SQLite 默认 999 参数上限留余量） | 未测 | 分块大小对批量删除耗时实测 |
| `SCAN_WAIT_BACKOFF_FIRST_SEC` / `SCAN_WAIT_BACKOFF_MAX_SEC` | 0.2 / 1.6 | 同名 | c) 沿用既有同口径（原用例断言 0.2→1.6 指数退避） | 未测 | Worker 回执 p95 与 DB 轮询成本实测后定档 |
| `PROBE_PROVIDER_MAX_CONCURRENCY` | 2 | `PROBE_PROVIDER_MAX_CONCURRENCY` | e) 初始保守值，待实测（Provider 级 probe 并发） | <undecided: 见“需要的测量”> | 平台侧探活并发与 429 误伤率实测后定档 |
| `WORKER_MAINTENANCE_PURGE_INTERVAL_SEC` | 3600s（下限 60） | `WORKER_MAINTENANCE_PURGE_INTERVAL_SEC` | a) §10.22.7「同一 1h 节流维护循环」 | 未测 | 清理耗时与台账增速 |
| `WORKER_CAPABILITY_STALE_HEARTBEATS` | 2 × 心跳（下限 1） | `WORKER_CAPABILITY_STALE_HEARTBEATS` | e) 四源未命中 | <undecided: 见“需要的测量”> | 心跳丢失后能力快照恢复时距分布 |
| `PROBE_CONNECTION_FRESH_SEC` | 1800s（下限 60） | `PROBE_CONNECTION_FRESH_SEC` | e) 四源未命中（连接态探测周期 + 一次往返的保守上界） | <undecided: 见“需要的测量”> | health/observe 回报间隔 p95 |

实测计划执行口径：全部为**只读采样**（Worker / 管理台日志里的耗时字段），不改业务
代码；采样窗口至少覆盖一个完整工作日与一次平台限流事件，避免只取快时段。

B2 补充（#7887）：`SYSTEM_LLM_CONNECT_TIMEOUT_SEC=8` 等表中默认值均为**初始保守值**，
不是代码缺陷；全部支持 env 覆盖，管理台“测试连接”的 8s 只影响该按钮最长阻塞，不参与凭据
可用性判定。实测前保持默认即可，实测完成后按上表只改 env；新增/已有调用点均有 env 覆盖回归测试。

调整示例（不改代码、无需重启）：`WORKER_SCAN_TIMEOUT_SEC=180`、
`SCAN_JOB_TIMEOUT_SEC=900`、`WORKER_JOB_MAX_ATTEMPTS=6`、
`WORKER_JOB_RETRY_BACKOFF_SEC=10,30,120,600`、`DEVBOX_REISSUE_COOLDOWN_SEC=120`、
`PROBE_CONNECTION_FRESH_SEC=900`。所有解析函数都在调用时读 env（既有调用点同样生效）。

回归看护：超时族与常量族各有一组用例，断言 env 覆盖生效、非法值回落默认、下限夹紧；
契约侧的值口径由契约用例钉住。

---

## 10.23 执行模型不变量与判定标准

> 10.22 是执行模型的唯一权威；本节只保留不变量与判定标准，避免与 10.22 重复叙述。

### 10.23.2 不变量（Invariants）

```text
I1 唯一入口：所有沙箱操作都必须先产生 job（probe/health/scan/observe/
   cleanup/check_template/kill_sandbox），控制面不直接调 adapter。
I2 唯一 claim：job 只能由凭据匹配的 Worker claim；控制面进程没有 claim 路径。
I3 无执行器不回落控制面：probe 等入口无在线 Worker / 能力不匹配 -> 409（NO_*_EXECUTOR）；
   管理台 scan（scan-templates 200、scan-jobs 202）与已发布 settings scan/check（200）按向前兼容软入队（queued + reason），等 Worker 上线领取；
   任何情况下都不得回落控制面执行。
I4 幂等：重复 claim/重复回报按 job 状态机处理；重复 kill 返回 already。
I5 租约：claim 写 lease_until；Worker heartbeat 续租；过期回收 queued。
I6 终态必须有证据：probe 成功必须有 probe:<job_id> 台账行；
   kill 成功必须平台侧不存在（或已 killed）；缺证据判 failed。
I7 结果收敛：admin kill 入队后由 Worker 回执驱动台账 killed + 任务终态（前端轮询 job_id）；
   sweeper 只做兜底，不是主路径。
I8 资格前置：无可用 LLM 的任务不 claim（queued + LLM_NOT_CONFIGURED），
   attempts 不增长；配置后自动恢复。
I9 状态显式：worker/executor/llm/effective 四层状态 + reason，
   UI 不只显示"可用/不可用"。
```

### 10.23.5 落地状态（不夸大）

worker-pull 已覆盖 probe / validate_cred / kill_sandbox / check_template / scan /
health / observe / cleanup；"控制面执行器选择开关"的 mgmt/auto 回落与"仅 Worker 管理"
开关均已删除，静态用例守护控制面侧零直连。

### 10.23.7 判定标准（可执行）

```text
静态：grep 确认控制面侧无沙箱 adapter 直连（注释/类型除外）。
运行时：停掉所有 Worker，调用 probe/observe/kill -> 409；调用 settings scan/check 与管理台
scan -> 200/202 + status=queued + reason（settings scan/check 能力不匹配仍 409）；不产生沙箱、不回落控制面。
正向：起 Worker -> job 被 claim，结果回写，审计/trace 可关联。
回归：删除任一 job_type 或改错 claim 条件，对应用例必须红。
```

### 10.23.9 Worker 能力/版本可视化

```text
边界：不新增能力表、不改 claim 过滤；heartbeat/claim 的 capabilities 与 worker_version
落到既有 provider_workers 三列（worker_version / supported_job_types /
capabilities_updated_at），管理台只读该快照。升级入口只展示说明与命令模板，
绝不远程执行。

能力三档：
  历史类型（老包默认）：probe / health / scan / observe / cleanup
  新契约类型（声明 capabilities 且 worker_version 非空才投递）：
    check_template / kill_sandbox / validate_cred
  老 Worker 未声明 -> 只拿历史类型；新类型不投递，不是先 claim 再失败。

版本判定：worker_version 是安装包指纹 h-<manifest>，不做语义化版本比较，只与
worker_package.worker_code_version() 做等值判断；不等只表示"不是当前包"，不推导能力。

读取与降级：JSON 空/非法、worker_version 空、capabilities_updated_at 超过
2×WORKER_HEARTBEAT_SEC（240s）、读表失败或无 provider_workers 行 -> source=unknown，
supported/missing/upgrade_required 全为 null；未知不得用 [] 冒充"不支持"。

响应字段：worker_version / worker_version_stale / supported_job_types /
missing_job_types / upgrade_required / upgrade_state(ok|stale|upgrade_required|unknown) /
capability_source / capability_evidence / upgrade_hint；Provider 行汇总 worker_version(s)、
supported_job_types 并集、missing_job_types（所有 Worker 都无且无未知）。

UI：Worker 行、Provider 详情 Worker 行、Worker 编辑页均给"升级指引"，弹层展示当前 vs
期望版本 + 命令模板 + 文档路径，并明确提示只展示不执行。老 Worker 三列为空显示灰色
"未声明"；只有显式声明且缺新类型才标"不支持/版本过低"。
```

---

## 10.24 可观测性：Traces + Profiles（代码已接，平台待部署）

> 本节描述可观测性接入要求（Traces + Profiles）。不再接受"后端未部署，所以只传播 ID"的旧口径。代码侧 span / W3C traceparent /
> Pyroscope 标签已全部接线；Tempo/Pyroscope 后端由平台部署，未部署时只能是 **no-op**
> （不阻塞、不报错、不伪造数据）。本节的"已完成"指代码接线与 InMemory 导出器证据，
> 不表示已在 Tempo 检索到真实数据。

### 10.24.1 代码侧已接（可回归）

- Traces（`src/kernel/otel.py::feature_span`）：
  - `worker_job.enqueue`（控制面入队，trace 根）：带 `provider_id/job_type/job_id/trace_id`
    属性，写 `payload_json._trace_id`（32 hex 真实 trace id）与 `payload_json._traceparent`（W3C）；
  - `worker_job.claim`（控制面 claim）：按 payload traceparent 恢复父上下文，同事务把 claim
    span 的 traceparent 回写 payload；
  - `worker_job.execute`（Worker 领取后执行）：按 payload traceparent 续链，结果回报携带
    `result._traceparent`；
  - `worker_job.report`（控制面回报）：按 result/payload traceparent 恢复父上下文，parent
    指向 claim 或 Worker 执行 span。
  - 全链 fail-open：`OTEL_EXPORTER_OTLP_ENDPOINT` 未配置时 `feature_span` 返回空上下文，
    零 span、零导出；配置后由 OTel SDK 异步批量导出，Tempo 不可达不影响业务。
- Profiles（`src/kernel/profiling.py::feature_profile` / `worker_job_profile`）：
  - 标签 `feature=worker_job`、`operation=execute`、`provider_id`、`job_type`（均为低基数；
    `job_id` 只进 Trace 属性，绝不进 Pyroscope 标签）；
  - `PYROSCOPE_SERVER_ADDRESS`（兼容旧名 `GRAPE_PYROSCOPE_ENDPOINT`）未配置或 SDK 未安装时
    返回 `nullcontext`，零启动开销、零副作用。

### 10.24.2 平台侧待部署（未部署前不得宣称验收通过）

| 能力 | 平台组件 | 需要的配置 | 未配置时的行为 |
| --- | --- | --- | --- |
| Traces | Tempo（OTLP/HTTP 4318） | `OTEL_EXPORTER_OTLP_ENDPOINT=http://<tempo>:4318` | no-op，不产生 span |
| Profiles | Pyroscope server | `PYROSCOPE_SERVER_ADDRESS=http://<pyroscope>:4040` | no-op，不采集 |

### 10.24.3 验收命令（代码侧 / 平台侧分开）

```bash
# 代码侧（不需要 Tempo/Pyroscope）：InMemory 导出器证明 span/标签真实接线
DEVOPS_DB_BACKEND=sqlite python -m pytest \
  tests/mgmt/test_worker_job_trace_id.py \
  tests/arch/test_a13_observability_contract.py -q
python scripts/check-arch.py          # 必须 PASS

# 平台侧（需要 Tempo/Pyroscope 已部署并配置上面的 env）
# 1) 入队一条 health job，从日志 [worker-job] enqueued ... trace_id=<id> 拿 trace id
# 2) 在 Tempo 按 trace id 检索（TraceQL / HTTP API）：
curl -s "http://<tempo>:3200/api/search?tags=service.name%3Dgrape-task" | jq
curl -s "http://<tempo>:3200/api/traces/<trace_id>" | jq '.batches | length'
# 3) Pyroscope 按标签查 CPU（需先跑几条 job 产生采样）：
#    UI: http://<pyroscope>:4040 -> {feature="worker_job", provider_id="...", job_type="health"}
```

验收判定：Tempo 能按同一条 trace_id 搜到 `worker_job.enqueue → claim → execute → report`
四段；Pyroscope 能按 `feature=worker_job` + `provider_id/job_type` 下钻。两者都要求平台
端点已配置；**当前仓库环境没有 Tempo/Pyroscope 后端，只能完成代码侧验收，平台侧记为
待部署**。

---

## 附录 A · 最小回归集

```bash
# 架构与契约
python -m pytest tests/arch/test_a13_observability_contract.py \
                 tests/arch/test_job_table_convergence_guard.py -q
python -m pytest tests/contracts -q
python scripts/check-arch.py                  # layering PASS
python scripts/check_comment_hygiene.py       # 注释卫生 OK
python scripts/check-doc-redaction.py         # docs 敏感值 0 命中
python -m compileall -q src
```

判读：任何一条红都视为回归；与本次改动无关的存量红单独记录，不计入本次改动结论。

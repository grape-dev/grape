# 13. 服务端环境变量速查表

> 面向：Grape 服务端部署与运维。列出服务端读取的环境变量、含义、默认值与出处。
> 敏感信息：本文只列**变量名与功能语义**，不含任何真实密钥值；示例一律 `<xxx>` 占位。

---

## 〇、约定

- **默认值**：来自代码（`config.py` 等）的 `os.environ.get("X", <默认>)`，未设置时取其默认。
- **出处**：变量在代码中读取的模块（如 `config.py`、`auth/providers.py`），供排查定位。
- **注入方式**：systemd `Environment=`、`configs/security.json`（安全类）、`configs/*.json`、根目录 `.env`（`src/api/run.py` 用 `os.environ.setdefault` 加载，**不覆盖已存在的环境变量**）。
- 完整清单以代码为准；本文覆盖 `src/` 全部 `os.environ.get/getenv` 读取点（审计于 `2026-10-20`）。

---

## 一、核心安全类

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `JWT_SECRET` | JWT 签名密钥（HS256）。`configs/security.json` 的 `jwt` 池优先且严格校验（池非法时任何环境 mgmt 启动失败、签发 fail-closed，不回退本 env/随机）；**生产判据（`env=production` 或 DB/主机 prod 标记）命中且无池时，本 env 再强也不得签发**（生产启动门禁要求配池）；非生产无池时未配置则回退进程内随机密钥。池内 <32 的 kid 验签直接拒绝；无 kid 旧 token 保留本 env 回退（生产下不能据此签发） | 空 | `api/jwt_utils.py` |
| `GRAPE_HOST_ENV` | 生产主机显式标记（`prod`/`production`，词边界匹配）：命中生产判据，与 `security.json` 的 `env=production`、prod DSN/库名/主机叠加；生产部署建议显式设置，作为首次启动 `security.json` 缺失/坏 JSON 时的判据兜底（last-known-good 首次无缓存时按空配置，见 key-rotation §6） | 空 | `api/security_config.py` |
| `GRAPE_FORBID_DERIVED_CREDENTIAL_READ` | 派生只读开关（默认关；`1/true/yes/on` 开启；env 变更需重启）：开启后凭据密钥环未命中不再按 `JWT_SECRET` 派生回落（`UnknownKeyError`/凭据缺失）；须等 011 清零+未登记扫描通过后逐台 canary 开启（`--no-scan-unlisted` 不证明覆盖完整；目标 kid 材料复用/dev 公钥/DB 异常等见 credential-key-separation） | 空（关） | `domains/mgmt/auth/credential_crypto.py` |
| `COOKIE_SECURE` | refresh_token cookie 的 Secure 标志。生产 HTTPS 必须 `true`；开发 HTTP 配 `false` | `true` | `config.py`、`api/main.py` |
| `TRUSTED_HOSTS` | Host 白名单（逗号分隔）。OAuth redirect_uri fallback 校验 Host header；全局 `webhook_url` / `server_base_url` 自动探测与 `_request_base_url` 仅采信白名单内合法 `host[:port]` 与 `http`/`https` 协议，未配置时不推导/不持久化全局 URL | 空（不自动探测全局 URL） | `auth/providers.py`、`domains/mgmt/user/db.py`、`api/middleware.py`、`api/server_common.py`、`domains/runtime/routes/runtime.py` |
| `TRUSTED_PROXY_IPS` | 可信反向代理 IP（逗号分隔，支持 CIDR；用于客户端来源判定）。未显式配置时不采信任何 `X-Forwarded-For`（fail-closed），来源一律取 TCP 对端 | 空 | `domains/mgmt/auth/client_ip.py` |
| `TRUSTED_PROXY_MARK` | 反代身份标记头 `X-Grape-Proxy-Mark` 的密钥。配置后，仅「对端在 `TRUSTED_PROXY_IPS` 内 且 标记头匹配」才采信 `X-Forwarded-For`；由 `deploy/install-nginx-grape-gateway.sh` 生成并同时写入 nginx 片段与 `grape.env`（env 为权威） | 空 | `domains/mgmt/auth/client_ip.py` |
| `GRAPE_DEV_VERIFICATION_CODE` | 开发/测试固定验证码（非生产可用）；生产启用会绕过真实邮件验证码 | 空 | `config.py`、`auth/email_service.py` |

> 安全启动门禁只在 mgmt（`api/main.py` / `api/grape_server.py`）执行：用户 `jwt` 池配置非法在**任何环境**都拒绝启动；生产判据 = `configs/security.json` 的 `env=production` **或** DB/主机 prod 标记（`GRAPE_HOST_ENV`、prod DSN/库名/主机），命中时检查 JWT 池/强密钥、管理端密钥（池或 env）、凭据加密、邮件、COOKIE_SECURE、OAuth redirect_uri 等；**生产判据且无 `jwt` 池禁止签发、生产门禁要求配池（强 `JWT_SECRET` 也不放行）**。管理端运行时签发/验签/热加载复用 `admin_jwt_config_error` 材料校验；凭据运行时（含未经启动门禁的 worker/runtime）拒绝复用 JWT 材料/dev 公钥/非法环签发（`KeyringConfigError`）。runtime/event/insight 不跑该门禁，缺凭据密钥/坏池在首次读写/签发验签时才失败；**last-known-good**：已成功加载后，读取/解析失败、文件缺失、顶层非对象或字段类型错误会保留旧配置（不清空/不降级），首次启动无 last-good 时缺失按空配置、坏 JSON 返回空并重试。上线前需逐进程核对配置一致（见 `docs/security/credential-key-separation.md` §3.5、`docs/security/key-rotation.md` §6/§9）。`JWT_SECRET` 与 `security.json` 相互独立：前者决定签名密钥是否稳定，后者决定判据/门禁配置。

## 二、邮件服务（生产门禁必需）

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `SMTP_HOST` | SMTP 服务器地址（与 `configs/email.json` 二选一） | 空 | `config.py`、`api/main.py` |
| `SMTP_PORT` | SMTP 端口 | `25` | `config.py` |
| `SMTP_USERNAME` | SMTP 认证用户名 | 空 | `config.py` |
| `SMTP_PASSWORD` | SMTP 认证密码 | 空 | `config.py` |
| `SMTP_TLS` | SMTP 是否启用 TLS | `true` | `config.py` |
| `SMTP_FROM_EMAIL` | 发件人地址（默认见 `config.py`） | 代码默认 | `config.py` |
| `RESEND_API_KEY` | Resend 邮件 API Key（与 SMTP 二选一） | 空 | `config.py`、`api/main.py` |

## 三、数据库

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `DEVOPS_DB_BACKEND` | 后端类型 `sqlite` / `mysql` | 读 `configs/db-backend.json` | `mysql_compat.py` |
| `DEVOPS_DB_URL` | MySQL 连接 URL（可含用户名密码） | 空 | `mysql_compat.py` |
| `DEVOPS_DB_HOST` / `PORT` / `USER` / `PASSWORD` / `NAME` | MySQL 连接拆分参数 | 从配置文件取默认 | `mysql_compat.py` |
| `DEVOPS_DB_PATH` | SQLite 库路径 | `data/sessions.db` | `config.py` |
| `GRAPE_SCHEMA_MODE` | 分 Schema 开关（`1`/`0`），显式值最优先；不设时按后端与拓扑取默认：SQLite 关闭，MySQL 统一 Schema 拓扑开启、领域分库拓扑关闭 | 按后端+拓扑自动判定（`db.py`） | `db.schema_mode_enabled()` |
| `GRAPE_DB_TOPOLOGY` | 分 Schema 拓扑声明：`unified`（一实例三 schema）/ `split`（一进程一库一实例）；覆盖自动检测 | 空（按主连接库名 ∈ `grape_mgmt`/`grape_runtime`/`grape_insight` 判定统一，否则分库） | `db._unified_topology_hint()` |
| `DB_POOL_MIN` / `MAX_CACHED` / `MAX_CONNECTIONS` | DB 连接池参数 | `2`/`16`/`32` | `mysql_compat.py` |
| `DB_POOL_DISABLED` | 禁用连接池 | 继承环境 | `mysql_compat.py` |
| `DB_BACKUP_KEEP` | 保留 DB 备份份数 | 代码默认 | `session_manager.py` |

## 四、对象存储 OBS

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `OBS_ENABLED` | 启用 OBS | `false` | `config.py` |
| `OBS_ENDPOINT` / `OBS_BUCKET` | OBS 地址与桶名 | 见 `config.py` | `config.py` |
| `OBS_ACCESS_KEY` / `OBS_SECRET_KEY` | OBS 凭据 | 空 | `config.py` |
| `OBS_PREFIX` | OBS 对象前缀 | `grape/prod` | `config.py` |
| `OBS_URL_EXPIRES` | 预签名 URL 过期秒 | `300` | `config.py` |
| `OBS_LOCAL_CACHE` | 本地缓存目录 | 空 | `config.py` |
| `OBS_MEM_CACHE_MAX_BYTES` / `OBS_ZIP_CACHE_MAX_BYTES` / `OBS_ZIP_CACHE_MAX_VERSIONS` | 存储缓存上限 | 代码默认 | `storage/__init__.py` |

## 五、调度 / 运行时（Worker）

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `DEVOPS_EXECUTION_MODE` | 执行模式（`direct` / `queue_local` / `queue_remote`） | 读配置 | `runtime/service.py` |
| `RUNTIME_MAX_CONCURRENT_TASKS` | 每实例并发上限 | 代码默认 | `api/event_pipeline.py` |
| `RUNTIME_TOKEN` | Worker 注册/心跳用服务端 token | 空 | `runtime/agent.py` |
| `RUNTIME_SERVER_URL` | Worker 回连服务端地址 | 空 | `runtime/agent.py` |
| `RUNTIME_INSTALL_DIR` | Worker 安装目录 | 空 | `runtime/agent.py` |
| `RUNTIME_STALE_SECONDS` | Worker 心跳过期秒 | 代码默认 | `runtime/service.py` |
| `RUNTIME_TASK_TIMEOUT` | 单任务超时秒；LLM 用户票 TTL = 本值 + 300s（默认 3900s/65 分钟）；`llm_broker` 轮换宽限省略时默认按票 TTL+300s 余量推导（默认 70 分钟），显式小于当前票 TTL 时拒绝轮换（`--status` 给 `grace_ttl_error`/`warnings`；调大本值后默认随之放大） | `3600` | `agent/hermes_acp.py` |
| `RUNTIME_TEXT_SILENT_TIMEOUT` / `RUNTIME_TOOL_SILENT_TIMEOUT` | 沉默/工具超时 | 代码默认 | `agent/hermes_acp.py`、`agent/hwcloud_acp.py` |
| `RUNTIME_OBS_FETCH_TIMEOUT` / `RETRIES` | Worker 拉取技能/场景超时与重试 | 代码默认 | `runtime/agent.py` |
| `RUNTIME_PROBE_INTERVAL` | Worker 探活间隔 | 代码默认 | `runtime/agent.py` |
| `RUNTIME_REREGISTER_INTERVAL` / `UPGRADE_*` | Worker 重注册/升级节奏 | 代码默认 | `runtime/agent.py` |
| `RUNTIME_DEVICE_NAME` | Worker 设备名 | 空 | `runtime/agent.py` |
| `RUNTIME_ROOT_MODE` / `GRAPE_AGENT_SANDBOX` | 特权/沙箱模式开关 | `off` | `runtime/agent.py`、`config.py` |
| `RUNTIME_EXTRA_SKILL_DIRS` | 额外技能目录（冒号分隔） | 空 | `runtime/agent.py` |
| `DEVOPS_WORKSPACE_DIR` | Worker 任务根目录（最高显式优先级；任务 cwd 与技能物化同源派生） | `~/grape-workspaces` | `kernel/config.py`、`engine/os_adapter.py` |
| `CHAT_CWD_BASE` | `DEVOPS_WORKSPACE_DIR` 未设时的任务根回退 | 空（回退 `~/grape-workspaces`） | `engine/os_adapter.py` |
| `RUNTIME_CWD_PREFIX_MAP` | 历史逻辑前缀映射（`源前缀=目标前缀`，逗号分隔），显式映射优先于默认 remap | 空 | `engine/os_adapter.py` |
| `TRUSTED_PROXY_IPS` | 可信反向代理 IP（逗号分隔，支持 CIDR）：仅这些代理的 `X-Forwarded-For` 才用于 runtime 鉴权失败预算/封禁键；**未显式配置时 fail-closed**（不采信任何 XFF，来源取 TCP 对端） | 空 | `domains/mgmt/auth/client_ip.py` |
| `TRUSTED_PROXY_MARK` | 反代身份标记头 `X-Grape-Proxy-Mark` 的密钥：配置后 XFF 采信须「对端在 `TRUSTED_PROXY_IPS` 内 且 标记头匹配」；由 `deploy/install-nginx-grape-gateway.sh` 生成，nginx 片段与 `grape.env` 同值（env 为权威） | 空 | `domains/mgmt/auth/client_ip.py` |
| `RUNTIME_AUTH_FAIL_MINUTE_LIMIT` | 同 IP 每 60s 鉴权失败上限，超过返回 429 | `10` | `domains/runtime/routes/auth_failure_budget.py` |
| `RUNTIME_AUTH_FAIL_HOUR_LIMIT` | 同 IP 每 3600s 鉴权失败上限，超过进入短期封禁 | `60` | `domains/runtime/routes/auth_failure_budget.py` |
| `RUNTIME_AUTH_BAN_SECONDS` | 短期封禁时长（秒），封禁期内入口直接 429 | `600` | `domains/runtime/routes/auth_failure_budget.py` |
| `RUNTIME_AUTH_FAIL_MAX_IPS` | 进程内计数条目上界：超出先清过期项，仍满按最久未见逐条淘汰（保留活跃封禁） | `10000` | `domains/runtime/routes/auth_failure_budget.py` |
| `RUNTIME_DISK_REPORT_STALE_SECONDS` | 节点磁盘容量上报陈旧窗口（秒）：超窗的内存/水位序列置 stale 并归零，claim 守卫 fail-open 计数 | `120` | `insight/observability/node_disk.py`、`runtime/service.py` |
| `RUNTIME_CLAIM_MIN_DISK_AVAIL_BYTES` | claim 派发预检：目标节点根分区可用字节下限，低于则跳过该节点（FIFO 跳过 / bound fail-closed） | `2147483648`（2 GiB） | `runtime/service.py` |
| `RUNTIME_CLAIM_MIN_INODE_AVAIL` | claim 派发预检：目标节点 inode 余量下限（仅 POSIX，`disk_inode_total>0` 时生效） | `1000` | `runtime/service.py` |
| `GRAPE_WORKTREE_ARCHIVE_KEEP` | 每 issue 重置归档快照保留份数（唯一份数保留开关，worktree_guard 与 sweeper 共用） | `10` | `runtime/engine/worktree_guard.py` |
| `SWEEPER_BUNDLE_MAX_BYTES` | 归档 bundle 全局字节上限，超限按 mtime 回收最旧（每 issue 最新一份不删） | `2147483648`（2 GiB），`0`=关闭 | `runtime/engine/cleanup.py` |
| `SWEEPER_BUILD_CACHE_MAX_BYTES` | bun 构建缓存全局字节上限，超限按条目回收最旧 | `2147483648`（2 GiB），`0`=关闭 | `runtime/engine/cleanup.py` |
| `SWEEPER_BUILD_CACHE_ROOT` | 构建缓存回收根（缺省 = `bun_cache_dir()`，即 `~/.cache/grape/bun-compile`；`GRAPE_BUN_CACHE_DIR` 可覆盖该默认） | 空（用 `bun_cache_dir()`） | `runtime/engine/cleanup.py` |
| `HERMES_HOME` | hermes 主目录 | `~/.hermes` | `config.py` |
| `HERMES_TOOL_PROGRESS_MODE` | hermes 进度模式 | 代码默认 | `runtime/hermes.py` |
| `GRAPE_LOCAL_CLAIMER` | 本地 claimer 模式 | 代码默认 | `runtime/local_claimer.py` |
| `GRAPE_DISABLE_LOCAL_ENGINE` | 关闭「本机直连引擎」（`credential_id=0`）识别：`1/true/on/yes` 生效，`0/false/off/空` 保持现状；等价于 `configs/engine-selection.json` 的 `disable_recognize_local_engine`（env 优先） | 空（= 识别本机引擎） | `runtime/engine/engine_select.py` |

## 六、流水线 / 事件

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `GRAPE_PIPELINE_MODE` | 流水线模式（`legacy` / `plugin`） | 代码默认 | `api/event_pipeline.py` |
| `GRAPE_STOP_TIMEOUT` | 优雅停机超时秒 | `20` | `api/run.py` |
| `SLOW_REQUEST_THRESHOLD_MS` | 慢请求阈值（监控） | `300` | `config.py` |
| `CONVERSATION_NO_OUTPUT_TIMEOUT` | 会话无输出超时（events） | 代码默认 | `api/routes/events.py` |
| `GRAPE_MAIN_PORT` | 主 API 端口（prompt URL 构造） | 代码默认 | `prompt_builder.py` |

## 七、IM / 飞书

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `BOT_LEASE_TTL` / `RENEW_INTERVAL` / `SWEEP_INTERVAL` / `GRACE` / `RENEW_FAIL_THRESHOLD` | bot 租约参数 | 代码默认 | `config.py` |
| `BOT_LEASE_DISABLED` | 关闭 bot 租约 | `false` | `config.py` |
| `IM_INSTANCE_TIMEOUT` / `STEAL_AFTER` / `ACQUIRE_COOLDOWN` / `HASH_VNODES` / `LEASE_STICKY` | 多实例 IM 分配参数 | 代码默认 | `config.py` |

## 八、场景 / 技能 / 知识库

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `GRAPESKILLS_REPO_URL` / `BRANCH` | 官方场景技能仓库地址与分支 | 代码默认 | `storage/scene_sync.py` |
| `SCENE_SYNC_INTERVAL` / `SKILL_SYNC_INTERVAL` | 场景/技能同步间隔 | 代码默认 | `storage/scene_sync.py`、`storage/skill_sync.py` |
| `GRAPE_DEV_TOKEN` | 开发用仓库访问 token | 空 | `storage/scene_sync.py` |
| `SKILL_STORAGE` | 技能存储模式（`auto`/本地/OBS） | `auto` | `config.py` |
| `SKILL_STORAGE_DIR` | 技能存储目录 | 代码默认 | `config.py` |
| `SKILL_MAX_EXTRACT_BYTES` | 技能内容提取大小上限 | 代码默认 | `api/routes/skills.py` |
| `KNOWLEDGE_CACHE_MAX` | 知识库缓存条目上限 | `1000` | `api/knowledge.py` |
| `KNOWLEDGE_MAX_CONTENT_BYTES` | 知识正文大小上限（默认 100KB） | `102400` | `api/routes/knowledge.py` |
| `GRAPE_LINKED_REPOS` | 关联仓库信任域配置 | 空 | `prompt_builder.py` |
| `GRAPE_ISSUE_TARGET_ALLOWED_ORGS` | Issue 正文声明目标仓的信任白名单（逗号分隔 `owner` 或 `provider:owner`，`*` 为显式全量风险）；超出「同平台同 org」的声明须在此登记才并入换券授权面 | 读 `runtime-config.json` `issue_target.allowed_orgs`，缺省空（预置信任须显式配置，示例文件含参考值） | `target_repo_dispatch.py`、`kernel/config.py` |
| `GRAPE_ISSUE_TARGET_CACHE_S` | Issue 正文读取成功缓存 TTL（秒） | `300` | `target_repo_dispatch.py` |
| `GRAPE_ISSUE_TARGET_FAIL_CACHE_S` | Issue 正文读取失败负缓存 TTL（秒），窗口内换券热路径不再同步重读 | `60` | `target_repo_dispatch.py` |
| `GRAPE_ISSUE_TARGET_AUTH_TIMEOUT_S` | 换券（认证热路径）正文读取超时（秒） | `5` | `target_repo_dispatch.py` |

## 九、AI 模型 / VLM / 云凭据（服务端）

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `VLM_BASE_URL` / `VLM_API_KEY` / `VLM_MODEL` / `VLM_MAX_TOKENS` | 图片理解 VLM 配置 | 空/代码默认 | `agent/image_understanding.py` |
| `HWCLOUD_PROVIDER_BASE_URL` / `API_KEY` / `MODELS` | 华为云 provider | 空 | `agent/hwcloud_acp.py` |
| `CODEARTS_MODEL` | CodeArts 模型 | 空 | `runtime/codearts.py` |
| `GRAPE_DEVSTAGE_FLAVOR_ID` / `CORES` / `MEMORY` | DevStage 模板规格 | 代码默认 | `api/routes/devstage.py` |
| `DEVOPS_DEVSTAGE_BASE_URL` | DevStage 服务地址 | 空 | `im/devstage_client.py` |

## 十、管理 / 部署

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `GRAPE_ADMIN_PASSWORD` | admin 初始化密码（首启） | 代码默认提示 | `api/db_setup.py` |
| `ADMIN_CONSOLE_URL` / `ADMIN_BETA_APPLY_API_KEY` | 管理台地址 / 申请 API key | 空 | `config.py` |
| `ADMIN_DB_HOST` / `PORT` / `USER` / `PASSWORD` / `NAME` | 管理台独立库（admin-db-split） | 空 | `featured_order.py` |
| `GIT_COMMIT` | 构建时注入的提交号（监控展示 / 前端 RUM 版本） | 空 | `observability/__init__.py`、`api/frontend_rum.py` |
| `GRAPE_VERSION` | 发布标识（tag 或构建号），渲染 shell 时写入 `<html data-version>` 与 Faro `app_version`；取值优先级最高 | 空（回落 `GIT_COMMIT` > 安装包版本） | `api/frontend_rum.py` |
| `METRICS_ADDR` | 监控指标暴露地址 | 代码默认 | `observability/__init__.py` |
| `GRAPE_DRAIN_FILE` | worker 停机摘流标记路径（存在即 `/readyz` 503） | `/tmp/grape-worker-draining` | `api/drain_state.py` |
| `GRAPE_MAIN_DRAIN_FILE` | main+webhook 停机摘流标记路径（与 worker 隔离） | `/tmp/grape-main-webhook-draining` | `api/drain_state.py` |
| `GRAPE_DRAIN_SECONDS` | 摘流后等待排空秒数（负数归零） | `5` | `api/drain_state.py` |
| `GRAPE_WORKER_PORT` | worker 端口（systemd 摘流/readiness 脚本使用） | `38082` | `deploy/systemd/grape-worker-*.sh` |
| `GRAPE_READY_TIMEOUT` | 启动 readiness 轮询超时秒数 | `60` | `deploy/systemd/grape-worker-ready.sh` |
| `GRAPE_CLIENT_RETRY_JITTER` | 客户端指数退避抖动比例（0~0.5） | `0.2` | `domains/runtime/engine/client.py` |
| `GRAPE_CLIENT_RETRY_BUDGET_SECONDS` | 单次请求重试总时长上限（0=不限） | `90` | `domains/runtime/engine/client.py` |
| `HEALTH_HEARTBEAT_MISSES_THRESHOLD` | 连续错过 N 个心跳间隔判离线（与静态阈值取大） | `3` | `domains/runtime/engine/health_scorer.py` |

## 十一、联网 / 代理

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `HTTPS_PROXY` / `https_proxy` | OAuth / 配置拉取的 HTTPS 代理 | 空 | `auth/providers.py`、`admin/config_store.py` |
| `PIP_INDEX_URL` | worker 打包时 pip 源 | 空 | `worker_package.py` |
| `UV_PYTHON_DIR` | uv python 目录 | 空 | `worker_package.py` |
| `GRAPE_CLI_REPO` | worker CLI 仓库地址 | 代码默认 | `worker_package.py` |
| `GITHUB_TOKEN` / `GITCODE_PAT` | 模板拉取用 GitHub/GitCode 个人 token | 空 | `api/routes/templates.py,110` |

---

## 十二、可调阈值（超时 / 熔断 / TTL / 告警）

> 均为进程级可调阈值，缺省值即当前代码默认；用于线上超时/熔断/TTL/告警调参的复核。

| 环境变量 | 作用 | 默认 | 出处 |
|----------|------|------|------|
| `GRAPE_EVENT_SHUTDOWN_GRACE_S` | 事件服务（uvicorn）优雅停机宽限秒：长阻塞退出前留给收尾的时间 | `15` | `apps/runtime/webhook/main.py` |
| `GRAPE_REPO_404_BREAKER_THRESHOLD` | 仓库身份 404 短熔断：窗口内命中次数阈值，达到即开熔断 | `3` | `api/git_repo_api.py` |
| `GRAPE_REPO_404_BREAKER_WINDOW_S` | 仓库身份 404 短熔断：统计窗口秒 | `60` | `api/git_repo_api.py` |
| `GRAPE_REPO_404_BREAKER_COOLDOWN_S` | 仓库身份 404 短熔断：开后冷却秒（冷却期内直接 404 不打上游） | `30` | `api/git_repo_api.py` |
| `GRAPE_REPO_404_STATE_MAX` | 仓库身份 404 状态表条目上界，超限清理窗口外且未熔断条目（防无界增长） | `4096` | `api/git_repo_api.py` |
| `GRAPE_REPO_BOT_NAMES_CACHE_TTL_S` | bot 账号名单进程内缓存 TTL（秒） | `60` | `api/git_repo_api.py` |
| `GRAPE_REPO_TAKEOVER_VCS_TIER` | 托管归属第三档开关（Issue #7632）：是否允许「该仓上游仓库管理员或组织所有者（admin/owner）」接管孤儿托管行与**认领无主仓**（两个闸门同受控；普通 maintainer 不够）；`0/false/no/off` 关闭整档，只保留平台组织归属两档（关闭后组织命名空间仓的接管死锁会复现） | `1` | `domains/mgmt/routes/repos.py` |
| `GRAPE_BOT_IDENTITY_CACHE_MAX` | bot 账号身份事实缓存条目上限（防无界增长；峰值规模与 /user 时延待测） | `1024` | `api/git_repo_api.py` |
| `GRAPE_LATEST_MSG_WARN_WINDOW` | `latest_task_messages` 失败留痕节流窗口秒（同 task 窗口内最多一条 WARNING） | `600`（`<undecided: pending-values>`） | `domains/runtime/public/__init__.py` |
| `GRAPE_LATEST_MSG_WARN_MAX_KEYS` | `latest_task_messages` 告警节流表条目上界（超限淘汰最早，防无界增长；超过硬顶 65536 按硬顶收敛） | `1024`（`<undecided: pending-values>`） | `domains/runtime/public/__init__.py` |
| `CLAIM_REJECT_LOG_WINDOW_S` | claim 拒绝日志窗口聚合：同 (runtime_id, reason) 每窗口只发首条 WARNING，到期摘要 `suppressed=N` | `600` | `domains/runtime/engine/service.py` |
| `RUNTIME_PROBE_FAIL_TRIP` | 本机直连引擎探活软失败降级阈值（连续 N 次 → `healthy=0`），与远端心跳同尺 | `2` | `domains/runtime/public/__init__.py` |
| `GRAPE_RELEASE_GUARD_ALERT_THRESHOLD` | 发布前一致性拦截突增告警阈值（窗口内拦截次数） | `20` | `kernel/release_guard_metrics.py` |
| `GRAPE_RELEASE_GUARD_ALERT_WINDOW_S` | 发布前一致性拦截突增告警滑动窗口秒 | `900` | `kernel/release_guard_metrics.py` |
| `QUEUE_STARVED_GATE` | 排队饿死派发前置闸门开关（`0/false/off/no` 关闭） | `true` | `runtime/engine/queue_starve.py` |
| `QUEUE_STARVED_SWEEP` | 排队龄期扫描开关（`0/false/off/no` 关闭） | `true` | `runtime/engine/queue_starve.py` |
| `QUEUE_STARVED_WARN_SECONDS` | 排队饿死软阈值秒：超龄只告警不改变任务状态 | `1800` | `runtime/engine/queue_starve.py` |
| `QUEUE_STARVED_CANCEL_SECONDS` | 排队饿死硬阈值秒：超龄自动取消任务（不低于软阈值） | `3600` | `runtime/engine/queue_starve.py` |
| `QUEUE_STARVED_MIN_AGE_SECONDS` | 排队龄期扫描下限秒：刚入队任务不参与扫描 | `120` | `runtime/engine/queue_starve.py` |
| `GRAPE_NODE_TMP_STALE_SECONDS` | 节点 /tmp 指标时效窗秒：超窗 host 序列置 stale 并归零 | `3600` | `insight/observability/tmp_usage.py` |
| `GRAPE_EVENT_AGENT_LOGS_BATCH` | events.agent_logs 拆条迁移单批行数 | `100` | `runtime/migrations/event_agent_logs.py` |
| `GRAPE_BASELINE_ESCALATE_THRESHOLD` | 同 Issue 连续同因失败升级人工的阈值 | `2` | `runtime/engine/service.py` |
| `GRAPE_BASELINE_PRECHECK_BEHIND_THRESHOLD` | 派发前基线预检的 behind 提交数阈值 | `50` | `runtime/engine/repogit.py` |
| `GRAPE_CONTRACT_DUMP_RETRY_ATTEMPTS` | 契约 dump 后台重试上限 | `3` | `api/server_tasks.py` |
| `GRAPE_CONTRACT_DUMP_RETRY_DELAY_SECONDS` | 契约 dump 重试间隔秒 | `20` | `api/server_tasks.py` |
| `DEDUP_RETRY_BACKOFF_SEC` | 去重探针降级前退避重试间隔秒（`≤0` 关闭重试） | `1.0` | `runtime/issues_center.py` |
| `DEDUP_RECHECK_DELAY_SEC` | 降级建单后后台补查重延迟秒 | `30` | `runtime/issues_center.py` |
| `RUNTIME_CRED_REJECT_ALARM_THRESHOLD` | 运行时凭据拒绝告警阈值（窗口内拒绝组合数） | `5` | `runtime/routes/runtime.py` |
| `RUNTIME_CRED_REJECT_MAX_KEYS` | 凭据拒绝计数表条目上界（防无界增长） | `2048` | `runtime/routes/runtime.py` |
| `RUNTIME_CRED_REJECT_MAX_SERIES` | 凭据拒绝指标序列上界 | `500` | `runtime/routes/runtime.py` |
| `RUNTIME_CRED_REJECT_ALARM_WINDOW` | 凭据拒绝告警滑动窗口秒 | `600` | `runtime/routes/runtime.py` |
| `GRAPE_ENV_EXTRA_PLAINTEXT_ALERT_INTERVAL_S` | env_extra 明文行告警节流窗口秒（同一 host/行类型每窗口最多 1 条） | `3600` | `runtime/engine/env_extra_security.py` |
| `GRAPE_ENV_EXTRA_PLAINTEXT_ALERT_MAX_KEYS` | env_extra 明文告警节流表条目上界（LRU 淘汰） | `4096` | `runtime/engine/env_extra_security.py` |
| `GRAPE_ENV_EXTRA_PLAINTEXT_ALERT_MAX_PER_HOST_KIND` | env_extra 每 (host, 行类型) 每窗口告警总量上限 | `20` | `runtime/engine/env_extra_security.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_TIMEOUT_SECONDS` | 看板 AI 生成 hermes CLI 子进程超时秒（正整数；缺失/非法时生成端点 422 显式禁用，无隐藏默认） | 空（关闭） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_MAX_PROMPT_CHARS` | 看板 AI 生成用户需求截断长度上限（正整数；缺失/非法时生成端点 422 显式禁用，无隐藏默认） | 空（关闭） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_SESSION_DELETE_TIMEOUT_SECONDS` | 生成后会话清理子进程超时秒（正整数；未配置或非法时跳过清理并留痕，不阻断生成） | 空（跳过清理） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_JOB_TTL_SECONDS` | 异步生成任务终态结果保留秒（未设/非法=不按时间过期） | `<undecided: 需要单次 hermes 生成耗时分布与客户端轮询窗口实测>`（未设=不按时间过期） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_ENTRIES` | 异步生成任务登记上界（未设=提交前清空终态任务，进行中保留） | `<undecided: 需要并发与提交速率实测>`（未设=仅清终态） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_RUNNING` | 异步生成并发执行数上限（未设=串行执行） | `<undecided: 需要 hermes 并发能力与资源占用实测>`（未设=串行） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_JOB_MAX_PENDING` | 异步生成排队上限（未设=不排队，饱和 429） | `<undecided: 需要真实提交速率与可接受排队时长实测>`（未设=不排队） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_DASHBOARD_GENERATE_ERROR_MAX_CHARS` | 异步生成错误文本截断长度（未设=不截断） | `<undecided: 需要网关/LLM 异常串长度分布实测>`（未设=不截断） | `insight/observability/dashboard_generate.py` |
| `GRAPE_OBS_TASK_EVENTS_POLL_SECONDS` | 任务事件 SSE 轮询间隔秒（正数；缺失/非法时端点 503 显式禁用，无隐藏默认） | 空（关闭） | `insight/observability/task_events.py` |
| `GRAPE_OBS_TASK_EVENTS_IDLE_CLOSE_MINUTES` | 任务事件 SSE 空闲心跳日志窗口分钟（正数；缺失/非法时端点 503 显式禁用；仅任务终态且无新消息时才关流） | 空（关闭） | `insight/observability/task_events.py` |
| `GRAPE_OBS_TASK_EVENTS_MAX_STREAM_MINUTES` | 任务事件 SSE 单流最长订阅分钟（正数；缺失/非法时端点 503 显式禁用，无隐藏默认） | 空（关闭） | `insight/observability/task_events.py` |
| `GRAPE_OBS_TASK_EVENTS_FETCH_LIMIT` | 任务事件 SSE 每轮增量拉取 task_messages 条数上限（正整数；未设=不限量、无 SQL LIMIT） | `<undecided: 需要任务消息增量批量与轮询负载实测>`（未设=不限量） | `insight/observability/task_events.py` |
| `GRAPE_OBS_TASK_EVENTS_STEP_TEXT_MAX_CHARS` | 任务事件 STEP_STARTED 展示文本截断长度（正整数；未设=不截断；stepName 恒为稳定 seq 键） | `<undecided: 需要任务消息 step 文本长度分布实测>`（未设=不截断） | `insight/observability/task_events.py` |
| `GRAPE_OBS_TASK_EVENTS_TOOL_RAW_MAX_CHARS` | 任务事件工具入参非 JSON 降级 `_raw` 截断长度（正整数；未设=不截断） | `<undecided: 需要工具入参异常串长度分布实测>`（未设=不截断） | `insight/observability/task_events.py` |
| `GRAPE_OBS_TASK_EVENTS_RAW_CONTENT_MAX_CHARS` | 任务事件 RAW 透传 content 截断长度（正整数；未设=不截断） | `<undecided: 需要 reasoning/error/done 文本长度分布实测>`（未设=不截断） | `insight/observability/task_events.py` |

---

## 十三、常见组合

| 部署形态 | 需关注变量 |
|----------|------------|
| 生产 HTTPS | `JWT_SECRET`、`COOKIE_SECURE=true`、`TRUSTED_HOSTS`、OAuth `redirect_uri`（`configs/oauth-providers.json`）、`SMTP_HOST`/`RESEND_API_KEY` |
| MySQL 后端 | `DEVOPS_DB_BACKEND=mysql` + `DEVOPS_DB_HOST/PORT/USER/PASSWORD/NAME` |
| OBS 存储 | `OBS_ENABLED=true` + `OBS_ENDPOINT/BUCKET/ACCESS_KEY/SECRET_KEY` |
| Worker 远端 | `RUNTIME_TOKEN`、`RUNTIME_SERVER_URL`、`RUNTIME_INSTALL_DIR` |
| 开发/测试 | `DEVOPS_DB_PATH`（独立测试库）、`COOKIE_SECURE=false`、`GRAPE_DEV_VERIFICATION_CODE` |

---

## References

- `src/config.py`：核心配置常量（DB/OBS/邮件/租约/IM）
- `src/auth/security_config.py`：`security.json`（env / JWT 池 / credential_keys）
- `src/api/jwt_utils.py`、`src/api/main.py`：JWT 密钥与启动门禁
- `src/auth/providers.py`：OAuth 与 `TRUSTED_HOSTS`
- `src/mysql_compat.py`、`src/session_manager.py`：数据库
- `configs/*.example.json`、`.env.example`：配置模板

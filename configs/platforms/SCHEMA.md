# configs/platforms 卡片 schema —— 凭据存储契约（F4/D106 定稿）

本目录每平台一个 JSON 卡（能力聚合点，键集=PlatformCard 字段，未知键整卡拒绝）。
本文钉死**仓库凭据存储**的显式契约，供加新平台卡时对照。

## 目录口径（开源审查 §1.4-1-10 / §3-5 登记）

本目录是**代码级默认平台卡**（feature 核心数据，不含任何凭据），不适用
「configs 只留 *.example」约定——卡是运行必需的默认数据而非环境配置；
部署侧覆写走 `meta.vcs_providers_config`（运行时配置），与默认卡分离。

## token_storage_field / webhook_token_field

| 取值 | 语义 |
|---|---|
| 显式 `""`（键存在） | **无物理列**。该平台仓库凭据唯一落点=`grape_t_repo_credentials` 单表，`db_setup._ensure_platform_storage_columns` 不会为该平台建 managed_repos 列 |
| 键缺席 | 回退派生列名 `bot_<provider>_token` / `<provider>_webhook_token`（gitcode/github 存量列语义，物理列+历史回落保留） |

- 显式 `""` 与键缺席是**两个语义**（构建层 `_explicit_or_default`）；`null`/缺键≠空串。
- F4 第一批（2026-11-11）：gitee、gitlab 置空（终态）；gitcode、github 保持派生列（列+历史回落，归后续批次）。

## grape_t_repo_credentials 单表契约

- **每仓库（repo_key）每 cred_type 至多一行**（表级 `UNIQUE(repo_key, cred_type)` 钉死；cred_type 值域 `{'bot','webhook'}`，平台由 repo_key 前缀承载）。
- **不加 `cred_slot`**：同仓同种类多凭据（如多 bot）是未来需求，出现时走单表轻迁移（加列/换键），当前卡 schema 与写路径零预留。
- 写路径唯一权威入口：`add_managed_repo`（归一逻辑键 `bot`/`webhook` 或存量列名别名）/ `_update_repo_bot_token` / admin `config_store` 轮换 / `db_setup` 回填迁移——新写入点须走 D90 契约评审。
- 写 rc 成功后**同一事务**置空 managed_repos 对应平台 token 列（渐进收敛，见 D106 设计分片；SQL 精确限定 `UPDATE managed_repos`——meta 表存在同名全局键 `gitcode_webhook_token`，严禁误伤）。

## 邀请权限与维护者门槛能力位

平台差异用卡数据声明，调用方不得按 provider/dialect 写分支：

| 键 | 形态 | 语义 |
|---|---|---|
| `invite_permission` | string | 默认邀请协作者的 permission |
| `invite_permission_by_owner_type` | `{User/Organization: permission}` | 按仓库所有者类型选择邀请 permission；非空时调用方必须解析 owner_type，失败按可重试错误处理 |
| `maintainer_roles` | `[角色/权限值, ...]` | 默认视为满足维护者门槛的权限值（统一小写；与 access_level 门槛同时生效） |
| `maintainer_roles_by_owner_type` | `{User/Organization: [角色/权限值, ...]}` | 按仓库所有者类型覆盖维护者门槛权限值 |

- GitHub 个人仓只支持 `pull/push/admin`（`maintain/triage` 返回 422），因此平台卡声明 `User: push`，维护者门槛 `User: [admin, write, push]`；组织仓保持 `invite_permission: maintain`，门槛 `[admin, maintain]`。
- 调用方通过统一解析入口读取能力位；类型未知时不得静默回退为维护者权限。

## 一实例一卡（Issue #3580）

自建 GitLab 等需要独立 host/凭据的实例**每实例一张卡**，卡文件名即 provider：

- 卡名仅 `[A-Za-z0-9_-]`、长度 1..64，显式拒绝 `@`（不得把账号语法混入前缀）；
- `host` 为裸主机名（可带合法端口）；`api_base` / `download_base` 默认 https，
  私网/本机实例允许显式 `scheme:"http"` 或 http 端点（公网 host 的 http 端点拒绝）；
  端点地址不得包含内嵌凭据、query、fragment、`..` 路径段；
- `ca_bundle` = 自建实例 TLS CA 的 PEM **绝对路径**（空=系统 CA），仅由 git 传输
  注入 `http.sslCAInfo`；改卡即生效，不引入环境变量；
- `repo_key` = `<卡名>:<group>/<sub>/<repo>`，`parse_repo_key` 原样保留多级路径；
- `scheme` 为可选卡字段（`http`/`https`），落 `grape_t_repo_platforms.scheme`；缺省按 `api_base`/`download_base` 链派生；
- `pr_web_path` 为可选卡字段（PR/MR 网页路径段，如 `merge_requests`/`pulls`/`-/merge_requests`），落 `grape_t_repo_platforms.pr_web_path`；表/契约整卡缺省时回落文件卡声明与 provider 模块能力位（GitLab `-/merge_requests`，其余缺省 `pull`）；
- GitLab 实例卡声明 `dialect="gitlab"`、`api_auth="private_token"`、
  `webhook_dialect="gitlab_v4"`、`webhook_verify="token_compare"`、`clone_auth="oauth2"`。

## webhook 归一化声明位（Issue #5302 D1）

平台差异用卡数据表达，**不得**落到 `webhook_dialect` 族（`gitee_v5` 被 gitcode/gitee 共用）。

| 键 | 形态 | 语义 |
|---|---|---|
| `webhook_action_map` | `{verb: event_type}` 或 `{family: {verb: event_type}}` | 平台动作 → canonical 事件类型；family 可为 `issue` / `pull_request`（含 `merge_request` 等别名）。值必须是在 `event_types.py` 登记的事件类型，未知值构建期整卡拒绝 |
| `webhook_body_paths` | `["a.b", ...]` | 正文回显有序回退链（点分路径），守卫读 `canonical_body` |
| `webhook_content_key_paths` | `["comment.id", ...]` | 内容键有序回退链，守卫读 `canonical_content_key` |
| `webhook_redact_keys` | `["password", ...]` | 入库前剥离的载荷键（声明位；消费在 C2 批次） |
| `webhook_object_family_paths` | `["path"]` 或 `[{"path": "...", "equals": "..."}]` | 命中（路径存在 / 值相等）即被评论对象是 PR；用于 GitHub `issue.pull_request`、GitLab/GitCode/Gitee `noteable_type` |

- 键缺席时使用内置默认（正文/content key 为存量回退链；对象族默认空=不改既有判定）。
- 表/契约整卡覆盖时，缺失的声明位回落到文件卡（存量表行无这些列，升级不静默丢失）。

## 跨平台能力位：鉴权形态 / 验签头 / 建钩子报文（Gitea 批次）

这三组键是「加一个平台」时最容易卡住的地方：以前它们被写死在 GitHub 约定里，平台差异只能改代码。
现在全部落在卡上，新增平台只要声明就能接上。

### `api_auth`（令牌塞进请求的哪个位置）

| 取值 | 形态 |
|---|---|
| `query_token` | `?access_token=<token>`（GitCode/Gitee） |
| `token_header` / `bearer_header` | `Authorization: Bearer <token>` |
| `private_token` | `PRIVATE-TOKEN: <token>`（GitLab） |
| `basic_pat` | `Authorization: Basic base64(":" + <token>)`——用户名位**留空**：Azure DevOps 的 PAT 与 Bitbucket 的 app password 都是这个形态；用户名一旦非空，上游会按「账号+密码」解析而不是按令牌解析 |

### `webhook_verify`（收到的请求怎么验）

| 取值 | 形态 |
|---|---|
| `hmac` | `HMAC-SHA256(raw_body, secret)`，头名与前缀由下面两键声明 |
| `token_compare` | 明文口令头逐字节比对（`X-Gitlab-Token` / `X-Gitee-Token`） |
| `basic_auth` | `Authorization: Basic base64(<用户名>:<口令>)`，只比对**第一个冒号之后**的口令；用户名由平台填写、内容不固定（Azure DevOps Service Hooks 就是这种）。口令为空一律拒绝 |

> 刻意**不提供** `none`：那等于对已托管仓库放行任何调用方，与本仓 fail-closed 的取向冲突。
> 平台若真的不带任何凭据，应由管理员关掉该仓库的 webhook，而不是在卡上留一个后门。

### `webhook_sig_header` / `webhook_sig_prefix`

只在 `webhook_verify="hmac"` 时有效（其余组合构建期整卡拒绝）。

| 键 | 缺省 | 说明 |
|---|---|---|
| `webhook_sig_header` | `X-Hub-Signature-256` | 验签头名（HTTP 头名格式，构建期校验） |
| `webhook_sig_prefix` | 见下 | 验签值前缀，如 `sha256=` |

前缀的缺省规则是「跟着头名走」：

- 头名未声明（还是 GitHub 那个）→ 前缀按 `sha256=`；
- 头名声明了但前缀没声明 → 裸 hex（Gitea `X-Gitea-Signature`、Bitbucket Server `X-Hub-Signature` 都是裸 hex）；
- 显式写 `""` → 裸 hex；显式写别的（如 `sha1=`）→ 按写的来。

### `webhook_create_form`（建钩子发什么 body）

| 取值 | body |
|---|---|
| `github`（缺省） | `{name, active, events, config:{url, content_type, secret}}` |
| `gitea` | `{type, active, events, config:{url, content_type, secret}}`——Gitea 认 `type` 不认 `name`，缺 `type` 整条 422 |

- 这三个键（`webhook_sig_header` / `webhook_sig_prefix` / `webhook_create_form`）都已落
  `grape_t_repo_platforms` 列：importer 按列名校验配置，缺列会把整张卡判为「未知配置键」直接拒绝，
  平台随之 orphaned/enabled=0。存量表由 `db_setup` 迁移 `repo-platforms-webhook-shape-columns` 补列。
- 表驱动部署里旧行没有这些列值，装配器会回落到文件卡声明（`card_sources._CARD_EXTENSION_FIELDS`），
  升级不会静默把 Gitea 的验签头丢成 GitHub 默认。

## Azure DevOps 批次：多级路径与 clone URL 形状

ADO 与 GitHub 族的差别不止"能不能配出来"，还有两处**形状**差异——repo_key 段数与
clone URL 形态。两者都做成了卡能力位，避免在调用点按 provider 名分叉。

### `owner_is_namespace`（repo_key 的 owner 段能不能含斜杠）

| 取值 | 切分方式 | 谁用 |
|---|---|---|
| `true` | 按**最后**一个 `/` 切（`grp/sub/repo` → owner=`grp/sub`） | GitLab 子组（`dialect="gitlab"` 时缺省为 `true`，历史行为） |
| `false`（缺省） | 按**第一个** `/` 切（`proj/repo` → owner=`proj`） | 其余平台；ADO 的 owner 是 project 单段（org 在 api_base 里） |

### `clone_url_template`（clone URL 长什么样）

缺省等价于 `{scheme}://{host}/{owner}/{repo}.git`。只有形状不同的平台才声明，例如 ADO：

```json
"clone_url_template": "{scheme}://{host}{api_path}/{owner}/_git/{repo}"
```

可用占位符只有五个，构建期校验（未知占位符 / 缺 `{repo}` / 不是完整 URL 都整卡拒绝）：

| 占位符 | 含义 |
|---|---|
| `{scheme}` | 卡上 `scheme`（缺省 https） |
| `{host}` | 卡上 `host` |
| `{owner}` / `{repo}` | repo_key 切出来的两段 |
| `{api_path}` | `api_base` 的路径段（ADO 把 org 放在这里，git URL 要复用它） |

### 落列与回落

- `owner_is_namespace` / `clone_url_template` 与上一批的三个键一样已落 `grape_t_repo_platforms`
  列（importer 按列名校验，缺列整卡拒绝），存量表由 `db_setup` 迁移补列；
- 表驱动部署里旧行没有列值，装配器回落到文件卡声明（`card_sources._CARD_EXTENSION_FIELDS`）。

### 默认可见性

`gitea` / `azuredevops` 两张卡随仓发布，但都写在
`repositories_platform_object.DEFAULT_HIDDEN_PLATFORMS` 里：它们的 endpoint 取决于
「实例 / 组织」而不是固定 SaaS（Gitea 自建域名各异，ADO 还多一层 org 路径），引导页
直接放出会产生"点了就能绑、绑完全是 404"的假可用平台。管理员在管理台确认主机与凭据
形态后开启即可（管理台列表不受该集合影响，始终显示全部平台行）。

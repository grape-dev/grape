# community 5 端点 JWT 换锁论证报告

> Issue: #7505（CLI 开放·批3）
> 开发基线: `weekly-mys`，派发快照 `749ec0e49d44a4b4b954dc1710e4298838b55c8a`
> 现场基线: `src/domains/mgmt/routes/community.py`（269 行）
> 阶段: 件一（论证）。本文件是唯一改动，`src/**` / `contracts/**` / `tests/**` 零改动。
> 先例: #7130 → !4005（12 个 autopilot 用户配置端点 `get_current_user` → `require_no_session_token` + 归属校验 + 写面审计）
> This doc contains no real IP, domain, password, account or token.

## 0. 结论摘要

**5/5 写端点全部换锁**：`create_post` / `add_comment` / `toggle_like` / `upload_image` / `upload_md` 的依赖从 `get_current_user` 换为 `require_no_session_token`。三个公开 GET（`/posts`、`/posts/{pid}`、`/stats`）维持不动。

- 换锁是**开放通道**，不是收紧：现在只有 JWT 能调；换后 JWT 行为完全不变，新增 `grape_` API Key 通道，`tk_` / `tko_` 仍被 `user_scope` 闸门 403。
- 换锁**不能裸放**：写面必须同时落归属语义与审计。把「依赖替换 + 5 个 `community_*` 审计事件登记 + 上传附加件」作为同一张授权单，不可拆。
- 论证过程发现 2 个**必改点**（本阶段只记录、不改代码）：
  - **M1（阻断级）**：`_UPLOAD_DIR` 相对 `__file__` 上溯层级数错一，写入目录与 `StaticFiles` 服务目录不一致；容器内写入父目录不可写，`upload_image` 在镜像布局下会直接失败。
  - **M2（High）**：`EVENT_TYPES` 是 `frozenset` 白名单，未登记 `community_*` 时审计调用点永不落库。
- 两条已知风险在复核后被**修正口径**：`/static/community_uploads/{uuid}` 不提供目录列表且 UUID4 不可枚举，真实风险是「拿到 URL 即匿名永久可读、无归属与回收」，不是「可枚举读取」；`grape_` 身份解析不经过组织/bot 特判，归属污染仅剩「操作者用服务账号的 key 发帖」这一预期语义，不是解析漏洞。

## 1. 取证与事实复核

### 1.1 端点清单（逐行核对）

| 端点 | 方法/路径 | 行 | 当前依赖 | 身份来源 | 请求体是否接受身份 |
|------|-----------|----|----------|----------|--------------------|
| create_post | `POST /api/community/posts` | 113 | `Depends(get_current_user)` | token `id` / `username` | 否（`title/content/category`） |
| toggle_like | `POST /api/community/posts/{pid}/like` | 178 | 同上 | token `id`（代码只取 `id`） | 否 |
| add_comment | `POST /api/community/posts/{pid}/comments` | 210 | 同上 | token `id` / `username` | 否（`content`） |
| upload_image | `POST /api/community/upload/image` | 237 | 同上 | token `username`（仅日志） | 否（multipart `file`） |
| upload_md | `POST /api/community/upload/md` | 256 | 同上 | token `username`（仅日志） | 否（multipart `file`） |

三个公开 GET（`list_posts` @40、`get_stats` @85、`get_post` @137）无鉴权依赖，不在换锁范围。

### 1.2 鉴权通道现状（`src/api/deps.py`）

| 通道 | 解析入口 | 校验内容 | `user_scope` | 当前能否调这 5 个端点 |
|------|----------|----------|--------------|------------------------|
| JWT | `get_current_user`（deps.py:92） | 签名 + 过期 + `token_version` + 账号 status + username 一致性 | 有 | 能（唯一在用的通道） |
| `grape_` API Key | `get_current_user_or_api_key` → `verify_api_token`（deps.py:291；定义于 `src/kernel/auth_sdk/auth_token.py`） | sha256 查表 + `revoked=0` + 账号 status | 有 | **不能**（`get_current_user` 只认 JWT） |
| `tk_` 会话 | 同上 → `verify_session_token` | 会话表 + 任务态分类 | 无 | 不能 |
| `tko_` 接管 | 同上 → `verify_takeover_token` | 接管会话表 | 无 | 不能 |

`require_no_session_token`（deps.py:415）本身零改动即可用：它依赖 `get_current_user_or_api_key`，按 `auth_caps.py` 的 `USER_SCOPE` 能力位判定，JWT / API Key / internal 放行，`tk_` / `tko_` 403。

### 1.3 从给定事实中修正的两处口径

1. **`_UPLOAD_DIR` 不只是「容器 workdir 漂移」**。`os.path.dirname(__file__)` = `src/domains/mgmt/routes`，再上溯 **4** 级加 `api/data/community_uploads`，落到 `<repo>/api/data/...`（容器 `/app/api/data/...`）。而静态服务挂载点由 `src/api/spa.py:106` / `src/api/server_common.py:814` 计算为 `<repo>/src/api/data/community_uploads`（容器 `/app/src/api/data/community_uploads`）；Dockerfile:168 把 `/app/src/api/data` 软链到 `/app/data/community_uploads`，故该挂载目录在容器内实际解析为 `/app/data/community_uploads/community_uploads`。两个目录不是同一个。到 `src/api` 只需上溯 **3** 级。详见 §8.1。
2. **`/static/community_uploads/{uuid}` 不能枚举**。Starlette `StaticFiles(html=False)` 对目录请求返回 404，没有目录列表；文件名是 `uuid4().hex`（32 位十六进制），不可猜。真实缺口是「已知 URL 即可匿名读取、永久有效、无归属/删除/回收」，性质是**匿名可读 + 不可撤销**，不是目录枚举。

## 2. 三通道校验强度对照

| 维度 | JWT（现状通道） | `grape_` API Key（换锁新增） | `tk_` / `tko_`（换锁后拒绝） |
|------|------------------|------------------------------|------------------------------|
| 凭据形态 | Bearer access token | `grape_` 前缀长期 key | `tk_` / `tko_` 前缀会话 token |
| 服务端校验 | 签名 + `exp` + `token_version` + status(5s 缓存) + username 一致 | sha256 查表 + `revoked` + status | 会话表 + 任务态分类 |
| 生命周期 | 短（含过期与全局吊销） | 长期（软吊销 `revoked=1`，可命名、可列出） | 任务/接管作用域，短 |
| 泄露后影响面 | 该用户会话，改密/登出可失效 | 该用户全部 `user_scope` 动作，直到手动吊销 | 仓库/任务作用域，无 `user_scope` |
| 身份归属 | `sub` → `grape_accounts` | `api_tokens.user_id` → `grape_accounts.username` | `user_id`（`username` 为空） |
| 能力位 | `USER_SCOPE=True` | `USER_SCOPE=True` | `USER_SCOPE=False` |
| 对 5 端点的语义 | 用户本人动作 | 用户本人动作（key 代表该用户） | 任务执行体，不是「人」，拒绝 |

结论：新增的 `grape_` 通道与 JWT 同处 `user_scope` 档，校验强度足够承载「发帖/评论/点赞/贴图」这类用户动作；`tk_`/`tko_` 是执行体凭据，拒绝是设计口径而非降级。

`grape_` 身份解析链没有任何组织或 bot 特判：`verify_api_token` 返回 `api_tokens.user_id`，`get_current_user_or_api_key` 再用它读 `grape_accounts.username`。因此不存在「组织身份被解析成用户」的路径。残余情形只有操作者主动使用服务账号的 key 发帖，内容归属该账号——这是 key 的预期代表关系，不是漏洞。换锁前置条件只需保证调用方使用个人 key。

## 3. 逐端点论证

### 3.1 汇总表

| 端点 | 滥用面（当前） | 归属语义 | 迁移成本 | 分档结论 |
|------|----------------|----------|----------|----------|
| create_post | 无频控，脚本可批量刷帖；标题/正文无长度上限 | 作者 = token 身份，无法伪造 | 依赖替换 1 行 + 审计 1 处 + 频控（可选） | **换锁**（写面审计 + 建议频控） |
| add_comment | 无频控，刷评论并推高 `comments_count`；无长度上限 | 同上；帖子不存在 404 已实现 | 依赖替换 + 审计 1 处 + 频控（可选） | **换锁**（写面审计 + 建议频控） |
| toggle_like | 可脚本批量刷赞；无频控 | `(post_id,user_id)` 唯一约束 + 查后删/插，天然幂等 | 依赖替换 + 聚合审计（可选） | **换锁**（幂等语义不变，审计聚合） |
| upload_image | 仅后缀白名单；无内容嗅探、无归属、无配额；整包读入后判大小 | 无归属落库，文件与用户无关联 | 依赖替换 + 审计 + 上传附加件（前置修 M1） | **换锁 + 上传附加件** |
| upload_md | 仅后缀白名单；整包读入后判大小；不落盘 | 无资源写入，无归属问题 | 依赖替换 + 审计 | **换锁**（维持不落盘） |

5/5 全部「换锁」，没有维持项；差异只在附加件。

### 3.2 create_post

- **现状**：`title.strip()` 空校验；`category` 非法回落 `tech`；作者写入 `user.id`/`user.username`；异常统一返回 `{"error": ...}`（HTTP 200）。
- **滥用面**：当前锁在 JWT 内，脚本要拿真实登录态，成本高；换锁后自动化成本下降，批量刷帖、重复内容、超长正文成为主要面。无频控、无长度上限、无内容去重。
- **归属语义**：作者身份唯一来源是 token；请求体无身份字段。无编辑/删除端点 → 不存在「改他人资源」IDOR。换锁后 API Key 代表其绑定用户，归属语义不变。
- **迁移成本**：`Depends(get_current_user)` → `Depends(require_no_session_token)`，返回 dict 字段兼容（`id`/`username` 均存在）。加一条 `community_post_create` 审计（`detail` 只放 `post_id/category/title_len`，不放正文）。
- **JWT 行为不变性**：`require_no_session_token` → `get_current_user_or_api_key` → 非前缀 token 仍走 `get_current_user`，校验与返回一致；Web 端零感知。
- **结论**：**换锁**。频控阈值进裁决卡，不在本阶段定值。

### 3.3 add_comment

- **现状**：`content.strip()` 空校验；先查帖子存在性，不存在 404（L217-219）；插入评论并 `comments_count+1`。
- **滥用面**：无频控、无长度上限，可在同一帖下刷评论并推高计数；`comments_count` 与真实行数的一致性依赖同一事务。
- **归属语义**：评论作者 = token 身份；无编辑/删除端点 → 无 IDOR。帖子归属不参与评论写入，任何登录用户可评论任何未删除帖，符合社区语义。
- **迁移成本**：同 create_post；审计事件 `community_comment_create`（`detail`: `comment_id/post_id/content_len`，不落正文）。频控建议与发帖同档。
- **JWT 行为不变性**：同上。
- **结论**：**换锁**。

### 3.4 toggle_like

- **现状**：先做帖子存在性 404；再按 `(post_id, user_id)` 查询，存在则删并 `likes-1`（带 `likes>0` 保护），不存在则插并 `likes+1`。
- **滥用面**：可脚本反复切换，但 `UNIQUE(post_id,user_id)` 保证同一用户对同一帖只有 0/1 状态，不能刷出多赞；换锁后自动化频率上升，主要面是「高频切换造成写放大」。
- **归属语义**：身份取 `user.id`；幂等去重由唯一约束兜底，换锁不改变语义。无「改他人点赞」面。
- **迁移成本**：依赖替换 1 行；审计建议按用户+帖聚合或仅记录切换结果（`detail`: `post_id/liked`），避免高频点赞淹没哈希链。频控（每分钟切换次数）是主要防护。
- **JWT 行为不变性**：同上。
- **结论**：**换锁**，审计聚合降噪。

### 3.5 upload_image

见 §4 专章。结论：**换锁 + 上传附加件**，且附加件中的路径修复（M1）是前置条件，不能把「换锁」单独上线。

### 3.6 upload_md

- **现状**：后缀 `.md/.markdown` 白名单；2MB 上限；`file.read()` 整包读入后判大小；`utf-8` 解码失败回落 `gbk(errors='replace')`；**不落盘**，只把文本回传给编辑器。
- **滥用面**：不产生存储占用与公开 URL；主要面是解码成本与超大请求体（整包读入后判大小，超限前已落临时文件）。返回内容为纯文本，服务端不执行，前端渲染风险由前端 markdown 渲染器承担（Out of Scope）。
- **归属语义**：无持久资源，不存在归属。
- **迁移成本**：依赖替换 1 行 + 审计 `community_upload_md`（`detail`: `filename/size/chars`，不落正文）。保留「不落盘」语义，不引入新存储面。
- **JWT 行为不变性**：同上。
- **结论**：**换锁**，维持不落盘。

## 4. 上传面增量风险专章

### 4.1 现状盘点

| 维度 | upload_image | upload_md |
|------|--------------|-----------|
| 类型校验 | 扩展名白名单 `{.png,.jpg,.jpeg,.gif,.webp}`（L240） | 扩展名白名单 `{.md,.markdown}`（L259） |
| 内容校验 | 无 magic bytes / 无解码探测 | 无内容校验（解码即返回） |
| 大小限 | 5MB，`file.read()` 后判断（L242-243） | 2MB，`file.read()` 后判断（L261-262） |
| 存储 | `<repo>/api/data/community_uploads/{uuid4hex}{ext}`（L245-248） | 不落盘 |
| 公开读取 | `/static/community_uploads/{filename}`（无鉴权） | 无 |
| 归属记录 | 无（仅日志打 username） | 无 |
| 配额/回收 | 无 | 无 |

### 4.2 缺口与风险评级

| 编号 | 缺口 | 影响 | 评级 |
|------|------|------|------|
| U1 | **写入目录与服务目录不一致（M1）**：`_UPLOAD_DIR` 多上溯一级，写 `<repo>/api/data`，服务读 `<repo>/src/api/data`；容器内 `/app/api` 对运行用户不可写 | 开发态：上传成功但 URL 404；镜像态：`os.makedirs` 失败 → 接口异常。**上传功能实际不可用** | **High（阻断）** |
| U2 | 只有扩展名校验，无 magic bytes / 解码探测 | 任意二进制可伪装成图片存盘；下游图片解码器暴露于畸形文件；扩展名决定响应 `Content-Type`，`.png` 内容不会按 HTML 执行 | Med |
| U3 | URL 匿名永久可读、无归属、无删除/回收 | 已知 URL 即可长期读取；无法按用户清理；无法追责 | Med |
| U4 | 无单用户配额 / 频率限制 | 存储可被持续占用；孤儿文件无 GC | Med |
| U5 | 大小判断在整包读取之后 | 超大请求体在拒绝前已写入临时文件（Starlette `SpooledTemporaryFile` 超过 1MB 落盘） | Low-Med |
| U6 | 无文件数/总量上限，无并发限制 | 批量上传可放大 U4 | Low |
| U7 | 文件名只保留扩展名，原始名仅日志 | 无法从存储侧还原语义，属设计取舍 | Info |
| U8 | `upload_md` 整包读入后判大小 | 2MB 内可控；GBK 回落会产生替换字符，但仅回传文本 | Low |

关于「可枚举」的更正：目录请求在 `StaticFiles(html=False)` 下返回 404，无列表；UUID4 hex 32 位不可枚举。U3 的准确表述是**匿名可读且不可撤销**，不是目录枚举。

### 4.3 上传附加件（授权后与换锁同单，不可拆）

1. **修 M1**：`_UPLOAD_DIR` 改为配置驱动或按 `src/api` 正确定位（上溯 3 级），并与 `spa.py` / `server_common.py` 的挂载点共用同一来源，避免两处各算一次。
2. **内容嗅探**：保留扩展名白名单；读取文件头做 magic bytes 校验（PNG/JPEG/GIF/WebP 各自签名），不匹配 400。
3. **归属落库**：新增上传记录（`user_id`、`filename`、`size`、`ext`、`created_at`），为配额、清理、追责提供依据。若本单不扩表，则至少在审计 `detail` 落 `user_id` + `filename`，但「无归属」缺口不闭环。
4. **配额/频控**：单用户单位时间上传次数与总量上限；阈值进裁决卡。
5. **大小前置**：在读取/落盘前依据 `Content-Length` 或流式累计拒绝，避免 U5。
6. **静态目录**：评估是否改为鉴权代理或带签名 URL；本单至少明确「URL 匿名可读」是已知接受项。
7. **M2 审计登记**：`community_upload_image` / `community_upload_md` 必须先登记进 `EVENT_TYPES`，否则写了也不落库。

## 5. 归属语义总论

- **身份唯一来源**：5 端点均从 token 取 `id`/`username`，请求体不接受身份字段；换锁后 API Key 的身份同样由 `api_tokens.user_id` 决定，客户端无法传入他人身份。
- **无 IDOR 写面**：当前无帖子/评论的编辑、删除端点，不存在「按资源 id 改他人资源」的入口。点赞是用户对帖子的一次布尔状态，天然受唯一约束限制。
- **后续新增编辑/删除端点时**：必须比对 `community_posts.user_id` / `community_comments.user_id`，fail-closed；参照 `src/domains/mgmt/routes/knowledge.py::_check_repo_member` 与 `autopilot.py::_check_task_access`。#7130 的教训是 `check_repo_access` 对 API Key 通道提前返回，所以在「资源归属」这类判定上不能依赖只对 JWT 生效的全局校验。
- **换锁不改变归属**：JWT 与 API Key 都落到真实用户；`tk_`/`tko_` 无 `user_scope`，换锁后直接 403，不会把任务执行体写成内容作者。

## 6. 迁移成本与实施成本估计

### 6.1 改动面（授权后二阶段）

| 文件 | 改动 | 量级 |
|------|------|------|
| `src/domains/mgmt/routes/community.py` | 5 处依赖替换；5 处审计调用；上传附加件（M1、嗅探、归属、前置大小）；可选频控 | 中 |
| `src/domains/mgmt/auth/audit.py` | `EVENT_TYPES` 登记 5 个事件 | 极小 |
| `tests/` | 双通道鉴权、审计读回、上传白名单/magic/超限、公开 GET 回归 | 中 |
| `contracts/**` | live 契约自动收录，`registry parse_operations` 生成，零手写 | 自动 |

### 6.2 工作量与风险

| 工作项 | 估时 | 依赖 |
|--------|------|------|
| 依赖替换 + JWT 回归 | 0.5 人日 | 无 |
| 5 个审计事件登记 + 调用 + 读回用例 | 1 人日 | M2 |
| 上传路径修复 + 挂载点统一 | 0.5 人日 | M1 |
| magic bytes + 前置大小 + 归属/配额 | 1.5 人日 | 上传记录表或审计归属 |
| 频控（若选 A 的默认档） | 1 人日 | 阈值裁决 |
| 全量测试 + 契约回读 + 前端回归 | 0.5 人日 | 上述完成 |

合计约 **4.5–5 人日**（不含频控则约 3.5–4 人日）。主要不确定性在「上传归属是否需要扩表」与「频控阈值」。

## 7. 风险表

| 风险 | 影响 | 概率 | 缓解 |
|------|------|------|------|
| `EVENT_TYPES` 漏登记 `community_*`（M2） | 审计静默为零，写面不可追责 | 高 | 验收要求读回 `audit_logs` 实际行；报告列为必改点 |
| `_UPLOAD_DIR` 路径错位（M1） | 上传失败或 URL 404；换锁后问题依旧 | 高 | 授权后先修路径再上线；纳入上传附加件 |
| 换锁后脚本刷写成本下降 | 刷帖/刷评论/刷赞；存储占用 | 中 | 频控进裁决卡；审计留痕 |
| API Key 长期有效且泄露 | 以该用户身份持续写 | 中 | key 可吊销；建议调用方用个人 key；后续可加 scope/有效期 |
| 上传 URL 匿名永久可读 | 内容长期公开、难回收 | 中 | 评估签名 URL/鉴权代理；至少记录归属 |
| 无 magic bytes | 畸形图片进入解码器 | 中 | 文件头校验 |
| 公开 GET 被误改 | 前端 401/白屏 | 低 | Out of Scope 明确；回归用例 |
| 论证越界改代码 | 违反阶段边界 | 低 | 本阶段 `git diff --stat` 只含 `docs/**` |

## 8. 必改点（授权后实施，本阶段不动代码）

### 8.1 M1：上传目录与服务目录不一致（阻断）

- 现场：`community.py:15` 从 `src/domains/mgmt/routes` 上溯 4 级 → `<repo>/api/data/community_uploads`。
- 服务：`spa.py:106` / `server_common.py:814` 以 `src/api` 为基准 → `<repo>/src/api/data/community_uploads`；容器内 `/app/src/api/data` 是 Dockerfile:168 指向 `/app/data/community_uploads` 的软链，故服务目录实际为 `/app/data/community_uploads/community_uploads`。
- 后果：开发态写入目录不被静态服务读取（URL 404）；容器内 `/app/api` 不在可写卷且父目录属主不是运行用户，`os.makedirs` 失败。
- 修复方向：以上溯 3 级为准；或抽公共配置项，让路由与挂载点读同一个值，避免两处各自推导。
- 归属：上传附加件第 1 项，**与换锁同一张授权单**。

### 8.2 M2：审计事件必须先登记

- 现场：`audit.py::log_audit` 在 `event_type not in EVENT_TYPES` 时仅 `warning` 后 `return`，调用点写了也永不落库（`scene_node_skill_set` 注释即此坑）。
- 需登记：`community_post_create`、`community_comment_create`、`community_like_toggle`、`community_upload_image`、`community_upload_md`。
- 验收：不只断言 `log_audit` 被调用，要读回 `audit_logs` 表确认行存在。

## 9. 件三设计稿（不落地）

与 #7130 / !4005 同构，授权后与换锁同一提交链落地：

1. **鉴权**：5 端点依赖 `require_no_session_token`；`tk_`/`tko_` 403，JWT/API Key/internal 放行。
2. **归属**：身份只取 token；当前无编辑/删除端点，故无 IDOR 写面。新增此类端点时必须比对资源 `user_id`，fail-closed。
3. **审计（N3：谁 / 什么 / 对什么资源）**：
   - `community_post_create`：`user_id`、`post_id`、`category`、`title_len`；
   - `community_comment_create`：`user_id`、`comment_id`、`post_id`、`content_len`；
   - `community_like_toggle`：`user_id`、`post_id`、`liked`（高频可按窗口聚合）；
   - `community_upload_image`：`user_id`、`filename`、`size`、`ext`、`sha256`（可选）；
   - `community_upload_md`：`user_id`、`filename`、`size`、`chars`。
   - `detail` 不落正文、不落 token、不落原始文件内容。
4. **上传附加件**：§4.3 全量。
5. **频控**：作为裁决卡选项，默认建议见 §10.2；不代用户定值。

## 10. 裁决卡素材

### 10.1 结论摘要

- 范围：community 5 个写端点，全部建议换锁；3 个公开 GET 不动。
- 通道：换锁后 JWT 不变，新增 `grape_` API Key，`tk_`/`tko_` 403。
- 附加件：写面审计（5 事件）、归属语义、上传面 7 项加固；其中路径修复 M1 与审计登记 M2 是上线前置。
- 成本：约 4.5–5 人日（含默认频控），不含频控约 3.5–4 人日。
- 停点：本报告完成后停在授权位，未授权不改 `src/**`。

### 10.2 选项与后果

| 选项 | 内容 | 后果 |
|------|------|------|
| **A（推荐）全部换锁 + 上传附加件** | 5/5 换 `require_no_session_token`；审计 5 事件；修 M1/M2；上传加 magic bytes、归属、配额、前置大小；加最小频控 | 达成 CLI 开放目标；写面可追溯、上传可用；成本最高；频控阈值需拍板 |
| **B 部分换锁（文本三枚先开，上传两枚维持 JWT）** | 仅 `create_post`/`add_comment`/`toggle_like` 换锁；上传继续 JWT，暂不修 M1 | 开放收益最小；上传路径缺陷保留（当前实际不可用）；拆分交付但不减少后续工作量 |
| **C 维持现状** | 5 端点继续只认 JWT | CLI 无法覆盖社区写面；与批3 目标冲突；不引入任何新风险，也不修复上传缺陷 |

频控默认建议（仅作拍板基线，未定值）：发帖 5 次/分/用户、评论 20 次/分/用户、点赞 60 次/分/用户、上传 10 次/分/用户并叠加日总量上限；超限 429。

### 10.3 查看入口

- Issue: #7505
- 论证报告: 本文件（`docs/issue-7505/lock-switch-argumentation.md`，随本单 PR 提供）
- 先例: #7130（12 端点换锁 + 归属 + 审计）、!4005（已合入）
- 现场代码: `src/domains/mgmt/routes/community.py`（`weekly-mys`）

### 10.4 可粘贴卡片正文

```
【来由】CLI 开放·批3：community 5 个写端点当前只认 JWT，CLI/脚本无法覆盖。
【背景】#7130/!4005 已验证 require_no_session_token + 归属 + 审计的换锁范式；community 同构，另有上传面增量风险。
【问题】是否授权按选项 A/B/C 之一实施？未授权不改代码。
【选项】
 A 全部换锁 + 写审计 + 上传附加件（推荐，约 4.5–5 人日）
 B 仅文本三枚换锁，上传维持 JWT（约 2 人日，上传缺陷保留）
 C 维持现状（0 人日，目标未达成）
【风险】审计漏登记会静默不落库；上传目录错位需先修；频控阈值需拍板。
【查看】Issue #7505；论证报告 docs/issue-7505/lock-switch-argumentation.md
```

## 11. 本阶段验收对照

- 三通道校验强度对照：§2
- 逐端点滥用面 / 归属语义 / 迁移成本 / 分档结论：§3（5/5 唯一结论）
- 上传面独立专章：§4
- 风险表：§7
- 实施成本估计：§6
- 必改点（不改代码）：§8
- 裁决卡素材（摘要 + A/B/C + 查看入口）：§10
- 零代码改动：本提交仅新增 `docs/issue-7505/lock-switch-argumentation.md`
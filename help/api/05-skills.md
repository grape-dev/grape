# Skills 技能接口（/api/skills）

> 对外公开，认证：`get_current_user_or_api_key`。
> scope（x-token-scope）：**读端点 = dual**（会话 token `tk_` 可调），**写端点以 user_only 为主**，
> 例外是两条「会话可写自己仓库技能包」的入口：`skills_upload` 与 `skills_update`（见下）。
> 2026-11-30 改判（原 2026-09-15 "batch A" 把只读端点一起收紧为 user_only，agent 任务里恒 403）：
> dual = `skills_list`、`skills_detail`、**子技能三端点**（`sub`/`sub get`/`package-sub`）、
> `skills_search`、`skills_stats`、`skills_agent_stats`、`skills_featured`、`skills_categories`、
> `skills_tag_suggest`、`skills_download`、`skills_upload`、`skills_update`；
> user_only = 删除/转档/元信息/点赞/评论等其余**写**动作（`skills_upload`/`skills_update` 对会话只开放
> 令牌绑定仓库下的仓库技能，个人与官方技能仍只认人类身份）。
> 改判依据见 `docs/weekly-13/read-scope-reclassification.md`。

## GET /api/skills — 技能列表

> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / 会话 token（`tk_`）均可调；repo 级条目仍按调用方身份判定 `readable`，见下「可读性标注」）
> CLI：`grape skills list`（operation_id=`skills_list`，命令名 ≠ 路径，见 README「CLI 命令映射」）。

| Query | 参数 | 类型 | 必填 | 说明 |
|------|------|------|:---:|------|
| `repo` | string | 否 | 仓库（scope 过滤）；取值 `owner/repo`（`$REPO_FULL_NAME` 为无 provider 前缀形式，另接受可选 `gitcode:`/`github:` 前缀）；**无独立 `--owner`**——owner 已含在 repo 全名中，列表按 repo 过滤、按调用方身份鉴权，不做 owner 派生 |
| `scope` | string | 否 | official / repo / user（缺省 = 全部；同 scope 维度过滤） |
| `agent_type` | string | 否 | vod/issue/coding/qa/sre/chat |
| `sub_scene` | string | 否 | 子场景英文 id（scaffolding/feedback-loop 等） |
| `q` | string | 否 | 关键字（skill_name / display_name / description 模糊匹配） |
| `sort` | string | 否 | `latest`（默认）/ `hot`（like_count） |
| `page` / `page_size` | int | 否 | 分页（page_size=0 时不分页返回全量） |

> 扩展字段：`is_featured, like_count, liked_by_me, scene_count, repo_count, scenes, sub_scene, sub_scene_id`。
> 可读性标注（Issue #4018）：每项含 `readable`（bool）与 `access`（`official`/`owner`/`repo`/`none`）——与 `skills_detail`/`versions`/`files`/`related` 同一读授权谓词：`readable=true` 的 id 在 by-id 族全 2xx，`readable=false` 全 403（含可执行指引），调用方读 list 即可判定，无需试探 detail。`owner_id` 等内部判定字段不对外输出。

| 出参 | 技能数组（见上过滤规则） |
| 返回 | 200 |

---

## GET /api/skills/categories — 技能分类

> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判——只读端点不要求 user_scope）
> CLI：`grape skills categories`（operation_id=`skills_categories`）。

| 出参 | `{categories: [...], tree: [...]}`（`categories` 为 Issue #179 旧一级列表；`tree` 为 Issue #2761 统一分类树） |
| 返回 | 200 |

---

## GET /api/skills/tag-suggest — 技能标签推荐

> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判——只读端点不要求 user_scope）

| Query | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `name` | string | 否 | 技能名称（关键词候选） |
| `description` | string | 否 | 技能描述（关键词候选） |

| 出参 | `{tags: [string]}`（规则型候选，最多 3 个） |
| 返回 | 200 |

---

## GET /api/skills/agent-stats — Agent 维度技能统计

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape skills agent-stats`。

| Query | `scope`（可选）、`repo`（可选；过滤规则与列表一致） |
| 出参 | 技能总数 + 各 agent_type 的技能数量 |
| 返回 | 200 |

---

## GET /api/skills/featured — 精选技能

> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判——只读端点不要求 user_scope）
> CLI：`grape skills featured`（operation_id=`skills_featured`）。

| Query | `limit`（可选，默认 5）、`repo`（可选，scope 过滤） |
| 出参 | 精选技能数组（is_featured=1 且 official，按 like_count 排序） |
| 返回 | 200 |

---

## GET /api/skills/stats — 技能统计
> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判——只读端点不要求 user_scope）
> CLI：`grape skills stats`。

| 出参 | `{skill_name: {scene_count: N, repo_count: N}}`（scene_skill_ref 聚合） |
| 返回 | 200 |

---

## GET /api/skills/search — 搜索技能
> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判——只读端点不要求 user_scope）
> CLI：`grape skills search`。

| Query | `q`（必填） |
| 出参 | `[{skill_id, name, display_name, description, match_reason}]`（先 skill_name 精准，再 description+display_name+agent_type 模糊） |
| 返回 | 200 |

---

## GET /api/skills/by-id/{skill_id} — 技能详情
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）
> CLI：`grape skills detail --id {skill_id}`（operation_id=`skills_detail`）。

| Path | `{skill_id}` |
| 出参 | `{id, skill_name, display_name, description, agent_type, skill_path, scope, owner_id, ...}` |
| 返回 | 200；404 |

---

## GET /api/skills/by-id/{skill_id}/download — 下载技能 ZIP
> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判——只读端点不要求 user_scope）
> 会话 token 下载按**绑定仓库**收窄：`repo` 缺省取 token 的 `repo_key`，显式传别的仓 → 403 `REPO_OUT_OF_SESSION_SCOPE`。
> CLI：`grape skills download --id {skill_id}`（operation_id=`skills_download`）。

| Path | `{skill_id}` |
| 出参 | ZIP（application/zip） |
| 返回 | 200 |

---

## GET /api/skills/by-id/{skill_id}/versions — 版本历史
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> operation_id=`skills_versions`（Issue #3168 详情页「版本历史」Tab）。

| Path | `{skill_id}` |
| Query | `page` / `page_size`（可选，分页，最新在前） |
| 出参 | `{versions: [{id, skill_id, version, change_note, uploaded_at, uploaded_by}], total, page, page_size}` |
| 返回 | 200；404 |

---

## GET /api/skills/by-id/{skill_id}/files — 包内文件清单
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> operation_id=`skills_files`（Issue #3168 详情页「资源」Tab）。

| Path | `{skill_id}` |
| 出参 | `{files: [{path, size}], file_count}`（官方技能从包内清单读取，用户技能解包枚举） |
| 返回 | 200；404 |

---

## GET /api/skills/by-id/{skill_id}/related — 相关技能
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> operation_id=`skills_related`（Issue #3168 详情页「相关技能」Tab）。

| Path | `{skill_id}` |
| 出参 | `{related: [{id, skill_name, display_name, description, agent_type, summary, tags, like_count}]}`（共享标签优先，同 agent_type 兜底，最多 6 条；本人可见范围内过滤） |
| 返回 | 200；404 |

---

## GET /api/skills/by-id/{skill_id}/comments — 评论列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> operation_id=`skills_comments_list`（Issue #3168 详情页「评论」Tab）。

| Path | `{skill_id}` |
| Query | `page`（默认 1）、`page_size`（默认 20，上限 50） |
| 出参 | `{comments: [{id, user_id, user_name, content, created_at}], total, page, page_size}`（最新在前） |
| 返回 | 200；404 |

---

## POST /api/skills/by-id/{skill_id}/comments — 发表评论
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403；需登录）
> operation_id=`skills_comments_create`（Issue #3168 D11：纯文本评论，≤1000 字）。

| Path | `{skill_id}` |
| Body | `{content: string}`（必填，≤1000 字） |
| 出参 | `{comment: {id, user_id, user_name, content, created_at}}` |
| 返回 | 200；400（空/超长）；404 |

---

## PATCH /api/skills/{skill_id} — 免传包更新元信息
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> operation_id=`skills_patch_meta`（Issue #3202：tags/summary/description/category/agent_type
> 原地更新，不产生新版本行；与 `POST /api/skills/by-id/{skill_id}/update`（需重传 ZIP 包）
> 互补：official 403、user 本人、repo 托管人）。
>
> 注意二者 scope 已不同：`update` 为 **dual**——会话 token（`tk_`/`tko_`）可更新**其绑定仓库**下的
> 仓库技能（scope=repo 且 owner 等于绑定仓库，其它一律 403）；`patch_meta` 仍是 user_only。

| Path | `{skill_id}` |
| Body | `{tags?, summary?, description?, category_id?, cat_l1_id?, cat_l2_id?, agent_type?, clear_category?, intro?}`（至少一项） |
| 出参 | `{message, skill_id, summary, tags, agent_type, category_id, cat_l1_id, cat_l2_id, ...}`（updated_at 已刷新） |
| 返回 | 200；400（无字段/非法值）；403；404 |

---

## POST /api/skills/upload — 上传技能
> scope（x-token-scope）：**dual**——用户（`grape_` API Key / JWT）可传个人或仓库技能；
> 会话 token（`tk_`）仅支持 **scope=repo** 且 `repo` 必须与 token 绑定的仓库一致（越权 → 403）。
> CLI：`grape skills upload`（命令路径即端点，见 README「CLI 命令映射」）。

请求头：`multipart/form-data`，字段：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `file` | ZIP | ✅ | 技能包（校验通过后落盘/存 OBS） |
| `scope` | string | 否 | `user`（个人技能，默认）/ `repo`（仓库技能） |
| `repo` | string | repo 时必填 | 仓库技能归属仓库（`owner/repo`） |
| `agent_type` | string | ✅ | 技能类型（vod/issue/coding/qa/sre/chat） |

> **owner 由服务端派生，不接受客户端传入**：
> - `scope=user` → 归属 `user["id"]`（当前登录用户）
> - `scope=repo` → 归属 `repo`（repo_key）
>
> 客户端**不传 owner_id**——owner 是服务端鉴权后的身份（技能所有者），若允许客户端指定会破坏越权隔离
> （他人 token 可借 owner_id 写他人段）。user 技能与 token 身份天然绑定，不存在「token 与 owner 不一致」。

| 出参 | `{"message": "...", ...}` |
| 返回 | 200；400 包结构非法/scope 非法/agent_type 非法；409 同名冲突；502 OBS 存储失败 |

---

## DELETE /api/skills/by-id/{skill_id} — 删除技能
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape skills delete --id {skill_id}`（operation_id=`skills_delete`）。

| Path | `{skill_id}` |
| 返回 | 200/204；400 被引用；404 |

---

## GET /api/skills/template — 技能模板 ZIP
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape skills template`。

| 出参 | ZIP（含 my-skill/ 示例） |
| 返回 | 200 |

---

## GET /api/skills/{skill_id}/sub — 子技能列表
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）
> CLI：`grape skills sub --id {skill_id}`（operation_id=`skills_sub_list`）。

## GET /api/skills/{skill_id}/sub/{sub_name} — 读子技能
> scope（x-token-scope）：**dual**（同左；agent 运行时按需加载子技能）
> CLI：`grape skills sub get --id {skill_id} --name {sub_name}`（operation_id=`skills_sub_get`）。

> 读授权（Issue #4018）：sub / sub get 与 `skills_detail` 同一谓词（official 公开 / user 仅本人 / repo 白名单，无权 403 带可执行指引）。两端点不接收 `repo` 查询参数：detail 的 `repo` 只在 `tk_` 路径追加「解析后须等于归属仓库」的额外收窄，不传等价于不做该附加收窄，因此 sub 端点不会比 detail 更宽（`tk_` 绑定仓库 ≠ 归属仓库时两处同样 403）。

## GET /api/skills/package-sub/{pkg_id}/{sub_name} — 包内子技能
> scope（x-token-scope）：**dual**（同左）
> CLI：`grape skills package-sub --package {pkg_id} --name {sub_name}`（operation_id=`skills_package_sub_get`）。

> 子技能接口返回 SKILL.md/references 内容，供 agent 运行时按需加载（三端点 session token 均可读）。

---

## POST /api/skills/{skill_id}/like — 点赞技能
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape skills like --id {skill_id}`（operation_id=`skills_like_toggle`）。

| 出参 | `{"liked": true, "likes": n}` |
| 返回 | 200 |

---

## POST /api/skills/convert — 转换技能（跨模式）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape skills convert --json '{"skill_name":"x","repo":"owner/repo"}'`（operation_id=`skills_convert`）。

请求头：`Content-Type: application/json`

请求体（ConvertSkillRequest）：`{"skill_name": "x", "repo": "owner/repo"}`

| 出参 | `{"ok": true, ...}` |
| 返回 | 200；400 |

---

## POST /api/skills/by-id/{skill_id}/convert — 技能原地互转 scope（Issue #3976）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：未开放（内部 Web 端点，operation_id=`skills_convert_scope`）。

请求头：`Content-Type: application/json`

请求体（ConvertScopeRequest）：`{"target": "user" | "repo", "repo": "owner/repo"}`（target=repo 时必填 repo）

| 出参 | `{"message", "skill_id", "scope", "owner_id"}` |
| 返回 | 200；400/403/404/409 |

原地转换：技能 ID、历史版本与场景引用保持不变，仅切换归属。

---

## PUT /api/skills/by-id/{skill_id}/content — 保存 SKILL.md（版本号不变，Issue #3976）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：未开放（内部 Web 端点，operation_id=`skills_save_content`）。

请求头：`Content-Type: application/json`

请求体（SkillContentRequest）：`{"content": "<SKILL.md 全文>"}`（≤1MB，仅个人技能）

| 出参 | `{"message", "skill_id", "content_hash", "version"}` |
| 返回 | 200；400/403/404 |

不写入版本表：保存后版本号不变；官方/仓库技能 403。

---

## POST /api/skills/by-id/{skill_id}/ai-fill — AI 填写技能元信息（Issue #3976）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：未开放（内部 Web 端点，operation_id=`skills_ai_fill`）。

读取 SKILL.md（截断至 `GRAPE_AI_FILL_CONTENT_MAX_CHARS`，默认 20000 字符）交平台 LLM 生成建议。

| 出参 | `{"summary", "description", "intro": {scope,steps,products,constraints,review}, "tags": [...]}` |
| 返回 | 200；400/403/404/502/503 |

仅返回建议、不落库；时延由上游 LLM 决定，受 `GRAPE_AI_FILL_TIMEOUT_SECONDS`（默认 60s）约束。

---

## POST /api/skills/by-id/{skill_id}/copy-to-repo — 个人技能复制为仓库技能（Issue #6499）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：未开放（内部 Web 端点，operation_id=`skills_copy_to_repo`）。

一键修复场景 scope 冲突：将个人技能复制为目标仓库的仓库级技能（源个人技能保留，非移动）。
同名仓库技能已存在时直接返回既有 id（幂等），供存量场景批量修复重复调用。

请求头：`Content-Type: application/json`

请求体（CopySkillToRepoRequest）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `repo` | string | ✅ | 目标仓库（`owner/repo`） |

| Path | `{skill_id}` |
| 出参 | `{"message", "skill_id", "target_skill_id", "copied": bool, "scope": "repo", "repo"}`（`copied=false` 时 `skill_id` 为既有仓库技能 id） |
| 返回 | 200；400（非个人技能）；403（无写权限）；404（技能不存在）；409（源包缺失/同名冲突）；502（OBS 读写失败）；503（OBS 未启用/源包缺失） |

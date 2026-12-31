# Scenes 场景接口（/api/scenes）

> 对外公开，认证：`get_current_user_or_api_key`。
> scope（x-token-scope）：**读端点 = dual，写端点 = user_only**。2026-11-30 改判：
> dual = `GET /api/scenes`（list）、`/with-pipeline`、`/market`、`/market/categories`、
> `/market/{id}`、`/market/{id}/applied`、`/market/{id}/experience-check`、`/tag-suggest`、
> `/{scene_id}/engine-status`、`/skills/{agent_type}`、`/{scene_id}`（detail）；
> user_only = create/update/delete/apply/copy/pin、advanced-options 写/reveal、branches 写、deploy-url 写。
> 会话 token 读场景时按**绑定仓库**收窄（`_resolve_scene_repo_key`，Issue #534）。
> 改判依据见 `docs/weekly-13/read-scope-reclassification.md`。
> A2A 交办：服务端校验目标 agent 是否在当前 Issue 场景的 `available_nodes`/`valid_targets` 内，不在则返回 `skipped: not_in_scene` 且不派发（`conflict_reason` 细分 `not_in_scene`/`node_disabled`/`skill_unresolvable`）。`nodes`=场景定义全量（含 disabled/unresolvable 节点，仅供展示/诊断），**可投递目标一律取 `valid_targets`**（`available_nodes` 仅展示可用性，Issue #3582）。

## GET /api/scenes — 场景列表

> scope（x-token-scope）：**dual**（会话 token `tk_` 可读；2026-11-30 由 user_only 改判）。
> agent 任务里需要列场景（跨仓 vod、PR 订阅、场景交接目标核对），不能只依赖 env `GRAPE_SCENE_ID`。
> CLI：`grape scenes list`（operation_id=`scenes_list`，命令名 ≠ 路径，见 README「CLI 命令映射」）。
> **跨仓不放开**（Issues #534/#529 的约束以更硬的方式继续成立）：`tk_` 不传 `repo` 时按 token 绑定
> `repo_key` 解析；显式传别的仓 → 403 `REPO_OUT_OF_SESSION_SCOPE`（`_resolve_scene_repo_key` 统一拦截）。

| Query | `repo`（可选；带 repo 时返回仓库级场景；缺省按会话/请求上下文解析，Issue #534）；`page`/`page_size`（可选，Issue #501 分页——不带 `page` 全量返回，带时 SQL LIMIT/OFFSET，total 恒返回）；`q`（可选，Issue #501 检索——name/display_name/description 三字段 LIKE，total 为命中数）；`sort`（可选：`id` 稳定序默认 / `latest` 按创建时间倒序）；`fields=minimal`（可选，Issue #501 C——跳过 nodes_json 反序列化，供只要名字/图标的下拉类调用方） |
| 出参 | `{"scenes": [...], "total"}`（minimal 时 items 的 nodes 为空数组） |
| 返回 | 200 |

---

## POST /api/scenes — 创建场景

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（CreateSceneRequest）：`{scene_id, name, description, scope: "repo"|"user", nodes: [SceneNodeInput], icon}`

> Issue #4041：场景节点可为**显式** `skill_id` 绑定 `user` 档个人技能（`skill` 名按名引用仍拒绝）。
> 个人技能随场景全仓共享，前端须提示风险；复制/市场应用/体验一律剥离为 `skill_pending`（同仓复制同口径）。

| Query | `repo`（可选） |
| 出参 | `{"ok": true, ...}` |
| 返回 | 200；400 scope 非法/参数缺失 |

---

## GET /api/scenes/branches/{owner}/{repo} — 仓库分支列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

> 场景配置中「工作分支」选择器用。

| Path | `{owner}` `{repo}` |
| 出参 | 分支名数组 |
| 返回 | 200；401 未配仓库 bot token |

## POST /api/scenes/branches/{owner}/{repo} — 创建仓库分支
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（CreateBranchRequest）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `branch_name` | string | ✅ | 新分支名 |
| `refs` | string | 否 | 源分支/引用（默认 main） |

| Query | `provider`（可空）、`repo_key`（可空，`<provider>:<owner>/<repo>` 精确匹配）、`force`（可空，布尔；仅平台管理员可用，跳过写仓凭据守卫并写审计） |
| Path | `{owner}` `{repo}` |
| 出参 | `{"ok": true, ...}` |
| 返回 | 200；400 `INVALID_SOURCE_REF`；409 `REPO_CREDENTIAL_INCOMPLETE`（**缺推送凭据**时返回，缺 webhook/验签密钥不拦；detail 里 `missing_fields` 是阻断项、`repo_missing_fields` 是全量缺项）；503 未配置仓库 token |

> 写仓凭据守卫的判据与动作实际需要的凭据对齐：建分支只用推送凭据，webhook/验签密钥
> 缺失不影响本接口（这类仓在「仓库接入」里另有修复入口）。

---

## GET /api/scenes/check-name — 校验场景名
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `name`（必填）、`scope`（必填，user/repo）、`repo`（可选）、`exclude_id`（可选） |
| 出参 | `{"available": bool, ...}`（同 scope+用户+仓库名唯一） |
| 返回 | 200 |

---

## GET /api/scenes/with-pipeline — 场景列表（含流水线）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `repo`（可选；缺省按会话/请求上下文解析，Issue #534）；`page`/`page_size`（可选，Issue #501 分页）；`q`（可选，Issue #501 检索——与 /scenes 同参同语义）；`sort`（可选：`id`/`latest`） |
| 出参 | `{"scenes": [{scene_id, name, display_name, description, work_branch, created_by, is_active, pipeline}], "total"}`（引擎在线字段 `offline_nodes`/`sre_unbound`/`all_offline` 已移出——改走 `GET /api/scenes/{scene_id}/engine-status` 按需探测） |
| 返回 | 200 |

---

## GET /api/scenes/{scene_id}/engine-status — 场景引擎在线状态（按需探测）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `repo`（可选，仓库级场景定位；缺省按会话/请求上下文解析，Issue #534） |
| 出参 | `{"scene_id", "offline_nodes": [tag...], "sre_unbound": bool, "all_offline": bool}`——单场景 × 各启用节点一次引擎池探测；探测异常降级为不标记（不拦需求创建）；场景不存在/静默回退 default 时返回全 False |
| 返回 | 200 |

---

## GET /api/categories/tree — 统一分类树
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：`grape categories tree`（operation_id=`categories_tree`）。

| Query | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `scope` | string | 否 | `scene` / `skill`；缺省=全部 |

| 出参 | `{scope, categories: [{id, parent_id, level, name, slug, icon, order_num, applies_to, children: [...]}]}`（Issue #2761 两级分类树） |
| 返回 | 200 |

---

## GET /api/scenes/market/categories — 场景市场分类
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | `{categories: [{id, name, slug, icon, order_num}], tree: [...]}`（`categories` 保留旧一级列表，`tree` 为 Issue #2761 统一分类树） |
| 返回 | 200 |

---

## GET /api/scenes/tag-suggest — 场景标签推荐
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `name` | string | 否 | 场景名称（关键词候选） |
| `description` | string | 否 | 场景描述（关键词候选） |

| 出参 | `{tags: [string]}`（规则型候选，最多 3 个） |
| 返回 | 200 |

---

## GET /api/scenes/market — 场景市场列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `q` | string | 否 | 关键字 |
| `category_id` | int | 否 | 旧分类 id（保留兼容） |
| `cat_l1_id` | int | 否 | 统一分类一级域 id（Issue #2761） |
| `cat_l2_id` | int | 否 | 统一分类二级子类 id（Issue #2761） |
| `sort` | string | 否 | 排序 |
| `scope` | string | 否 | official / repo（缺省=全部） |
| `repo` | string | 否 | scope=repo 时的 repo_key 过滤（owner/repo） |
| `featured_only` | int | 否 | 仅推荐 |
| `limit` | int | 否 | limit>0 且不传 page 时不翻页 |
| `page` / `page_size` | int | 否 | 分页 |

| 出参 | `{items: [...], total}` |
| 返回 | 200 |

---

## POST /api/scenes/market — 创建市场场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（CreateMarketSceneRequest）：`{name, display_name, description, scope: "repo", nodes, icon, obs_icon_key, file_id, category_id, recommended_template}`

| Query | `repo`（可选） |
| 出参 | `{"ok": true, ...}` |
| 返回 | 200；400 参数非法 |

## GET /api/scenes/market/{market_id} — 市场场景详情
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{market_id}` |
| 出参 | 场景详情（含基本信息 + 推荐模板 + 可用仓库列表） |
| 返回 | 200；404 |

## PUT /api/scenes/market/{market_id} — 更新市场场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（UpdateMarketSceneRequest）：字段同 create（scope != 'official' 的可改）。

| Path | `{market_id}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；400；404 |

## DELETE /api/scenes/market/{market_id} — 删除市场场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

> 硬删除用户自定义场景（`scope != 'official'`）。

| Path | `{market_id}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；404 |

## POST /api/scenes/market/icon-upload — 上传场景图标
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`multipart/form-data`，字段 `file`

> 格式 jpg/png/webp/gif，大小 ≤ 2MB；扩展名/Content-Type/文件头魔数三重校验；产生临时文件（自定义有效期）。

| 出参 | `{file_id, icon, obs_icon_key}` |
| 返回 | 200；400 格式/大小超限 |

---

## GET /api/scenes/market/{market_id}/applied — 是否已应用
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{market_id}` |
| Query | `repo` |
| 出参 | `{"applied": bool}` |
| 返回 | 200 |

---

## POST /api/scenes/market/{market_id}/apply — 应用市场场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{market_id}` |
| Query | `repo` |
| 出参 | `{"message", "scene_id", "credential_required": [...], "cleared_skills": [{node_id, skill, owner}]}`（Issue #4041：模板中的 user 档个人技能被剥离为节点 `skill_pending`，列表回执被剥离节点） |
| 返回 | 200；400（技能/绑定冲突）；409（同仓库同名场景） |

> 每次 apply 都创建独立的仓库级场景（`scene_id=custom-*`）；同一市场模板可在同一仓库重复应用，各自生成新场景，`market_scene_id` 仅作来源标记；只有场景名在同一仓库已存在时返回 409。

---

## POST /api/scenes/market/{market_id}/experience — 体验市场场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{market_id}` |
| 出参 | `{"ok": true, ..., "cleared_skills": [{node_id, skill, owner}]}`（Issue #4041：模板中的 user 档个人技能被剥离为节点 `skill_pending`，列表回执被剥离节点） |
| 返回 | 200 |

---

## GET /api/scenes/market/{market_id}/experience-check — 体验前检查
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{market_id}` |
| 出参 | `{"ok": bool, "reason": ""}` |
| 返回 | 200 |

---

## POST /api/scenes/market/{market_id}/like — 点赞场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | `{"liked": true, "likes": n}` |
| 返回 | 200 |

---

## GET /api/scenes/{scene_id} — 场景详情
> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）
> 会话 token 调用供 agent 按 `GRAPE_SCENE_ID`（env 注入）取当前场景详情（nodes/onboarding 等）。

| Path | `{scene_id}` |
| Query | `repo`（可选；Issue #534 缺省按会话上下文解析：显式 `repo` 优先 → `tk_` 绑定仓库 → 请求中间件 repo 上下文，权限校验不放松） |
| 出参 | `{id, name, nodes[], available_nodes[], valid_targets[], onboarding, scene_type}`（`id`=传入的 scene_id；`nodes`=场景定义全量（含 disabled/unresolvable）；`available_nodes`=可用节点（enabled 且 resolvable）；`valid_targets`=实际可派发目标名（id 或 tag 落在平台白名单内的名字）；`onboarding` 默认 `repo-onboarding`；`scene_type` 默认 `standard`；Issue #4041 起每个节点额外含 `resolvable`/`skill_scope`/`skill_owner`/`is_user_skill` 与 `scope_check{ok,skill,actual_scope,skill_scope,owner,is_user_skill,expected_scope,reason}`） |
| 返回 | 200；404（`error_code=scene_not_found`，报错附「跨仓库场景请附 --repo <owner/repo> 后重试」提示与 `candidates` 候选映射）；409（`scene_no_binding`）；403（`scene_forbidden`） |

> **Issue #6007 失效 id 降级**：`scene_id` 指向已重建前的旧 id / 已删除场景时，
> 响应 `detail` 返回结构化 `error_code`，并在 `candidates[]` 给出同名（重建后新 id）
> 或同 scope（当前仓库启用场景）候选，形如
> `[{id, name, display_name, scope, source}]`。Agent 应读取 `candidates` 重试，或用
> `grape scenes list --repo <owner/repo> --json-out` 反查后以有效 id 重新校验，
> 不应把 `scene_not_found` 直接当成「流水线无目标节点」而中断链路。

> Issue #4041 技能 scope 口径（单一判官 `scene_skill_scope.evaluate`）：
> - **显式 `skill_id` 有效 + `scope=user`** → 放行（`resolvable=true`、`is_user_skill=true`、`skill_owner` 可见）。
>   场景为全仓共享：其他成员触发也会执行该个人技能，技能停用/删除后派发会失败；长期共享请改用仓库级技能。
> - **仅技能名** → 永不隐式回退 user 档；冲突仍 400 并返回 `rebind_candidates`（保存/`apply_scene`/派发门禁一致）。
> - 复制/市场应用/体验：user 档节点一律剥离为 `skill_pending`（保留原名），目标场景不携带他人 `skill_id`；同仓复制同样剥离（复制即剥离，非仅跨仓）。

> Issue #568 两级解析：`tk_` 会话 token 未显式传 `repo` 且仓库作用域未命中该 scene_id 的场景行时，
> 回落**会话绑定**二级解析（session token → `agent_tasks` → issue 绑定场景，与 a2a handoff
> 场景可见性口径一致，两路返回一致节点集合）；显式 `repo` 行为不变（不放松权限）。

**示例（`default` 场景）**：

```json
{
  "id": "default",
  "name": "通用开发",
  "nodes": [
    {"id": "vod",    "tag": "需求分析", "skill": "vod-cli",    "mode": "emit", "next": "issue",  "handoff": "a2a",     "enabled": true, "engine_runtime_ids": []},
    {"id": "issue",  "tag": "任务拆解", "skill": "issue-cli",  "mode": "emit", "next": "coding", "handoff": "a2a",     "enabled": true, "engine_runtime_ids": []},
    {"id": "coding", "tag": "代码实现", "skill": "coding-cli", "mode": "emit", "next": "qa",     "handoff": "a2a",     "enabled": true, "engine_runtime_ids": []},
    {"id": "qa",     "tag": "质量审查", "skill": "qa-cli",     "mode": "emit", "next": "sre",    "handoff": "a2a",     "enabled": true, "engine_runtime_ids": []},
    {"id": "sre",    "tag": "运维部署", "skill": "deploy-cli", "mode": "emit", "next": "done",   "handoff": "complete","enabled": true, "engine_runtime_ids": []}
  ],
  "onboarding": "repo-onboarding",
  "scene_type": "standard"
}
```

> `nodes[]` 是场景定义全量（含 disabled/unresolvable 节点），每条含 Agent 阶段（`id`）、对应技能（`skill`）、下游（`next`，`done`=结束）、交办方式（`handoff`）；**它不是派发依据**。
> 可投递目标名**一律取 `valid_targets`**（与 `POST /api/a2a` 的接受集合同源一致，Issue #3582）；`available_nodes` 仅用于展示可用性（enabled 且 resolvable 的节点及其 id/技能），**不要直接把 `available_nodes[].id` 当派发目标**（组织/存量场景的 `org_*` id 会被 POST 白名单 400 拒绝）。
> 按 `nodes` 向 disabled（`conflict_reason=node_disabled`）或技能不可解析（`skill_unresolvable`）的节点交办会被 409 拦截；场景外目标为 `not_in_scene`。
> 删除某节点（如 `qa`）后：详情不再显示、也不会执行；**须同步把上游 `next` 改到下一个存活节点**，
> 否则该步派发时「node not found」而 `failed`（pipeline_executor）。

---

## GET /api/scenes/skills/{agent_type} — Agent 可用技能
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{agent_type}` |
| 出参 | 技能数组 |
| 说明 | Issue #978：每条技能含 `skill_id / skill_name / display_name / scope / owner_id`；**`(skill_id, scope, skill_name)` 共同构成前端选择的唯一键**——official/repo/user 三档允许同名技能共存（skill 表 `UNIQUE(skill_name, scope, owner_id)`），消费方不得用裸 `skill_name` 作选中/缓存 key（skill_id 优先，缺失时回退 `(scope, skill_name)`） |
| 返回 | 200 |

---

## PUT /api/scenes/{scene_id} — 更新场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（UpdateSceneRequest）：`{"name","description","nodes":[...]}`

| 出参 | `{"ok": true}` |
| 返回 | 200；404 |

---

## DELETE /api/scenes/{scene_id} — 删除场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 返回 | 200/204；404 |

---

## GET /api/scenes/{scene_id}/advanced-options — 获取高级选项
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{scene_id}` |
| Query | `repo`（可选） |
| 出参 | `{work_branch, custom_fields: [{name, value, is_secret, has_value?, scope, preset, description}], linked_repos}` |
| 说明 | Issue #885：`is_secret=true` 字段不再明文返回——`value` 恒为空串，`has_value` 标记是否已配置；明文按需取回走 `POST /advanced-options/reveal` |
| 返回 | 200；404 |

## POST /api/scenes/{scene_id}/advanced-options/reveal — 按需取回密钥字段明文（一次性）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> Issue #885（对齐 #474 reveal 模式）：密码二次确认 + 审计日志（不落明文）+ 当次返回（`Cache-Control: no-store`）+ 窗口高频限流（429）。

请求头：`Content-Type: application/json`

请求体（SceneAdvancedOptionsRevealBody）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `name` | string | 是 | 密钥字段变量名（`is_secret=true`） |
| `password` | string | 是 | 二次确认：当前 Grape 密码 |

| Path | `{scene_id}` |
| Query | `repo`（必填，owner/repo） |
| 出参 | `{name: "...", value: "..."}`（明文仅当次返回） |
| 返回 | 200；400（缺 repo / 缺密码 / 密码错误 / 非密钥字段 / 未设密码）；403（非归属人）；404（场景或字段不存在）；429（高频取回） |

## PUT /api/scenes/{scene_id}/advanced-options — 保存高级选项
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（AdvancedOptionsRequest）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `work_branch` | string | 否 | 工作分支（默认 main） |
| `custom_fields` | list | 否 | 自定义 key:value 数组 `[{key, value}]` |
| `custom_fields[].keep_value` | bool | 否 | Issue #885：密钥字段值未变更时置 `true`，服务端保留库内旧值（不回传明文；`is_secret` 空值或 `"********"` 掩码回显同样保留旧值） |

| Path | `{scene_id}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；400；404 |

---

## GET /api/scenes/{scene_id}/deploy-url — 获取场景访问地址
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{scene_id}` |
| Query | `repo`（必填，owner/repo） |
| 出参 | `{deploy_url: "..."}`（场景级，未登记为空串） |
| 返回 | 200；400（缺 repo）；403（非归属人）；404 |

## PUT /api/scenes/{scene_id}/deploy-url — 登记/编辑场景访问地址
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> 校验与需求中心部署 URL 一致：非空必须以 `http://` 或 `https://` 开头、长度 ≤512；空串=清除。

请求头：`Content-Type: application/json`

请求体（SceneDeployUrlBody）：`{"deploy_url": "http://1.2.3.4:5000"}`

| Path | `{scene_id}` |
| Query | `repo`（必填，owner/repo） |
| 出参 | `{"deploy_url": "..."}` |
| 返回 | 200；400（缺 repo / URL 非法）；403（非归属人）；404（场景不存在或未激活） |

---

## POST /api/scenes/apply/{owner}/{repo} — 应用场景到仓库
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（ApplySceneRequest）：`{"scene_id": "default"}`

| Path | `{owner}` `{repo}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；400 |

---

## 场景节点（SceneNodeInput）字段

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string | 节点 id |
| `tag` | string | 标签 |
| `skill` | string | 技能名 |
| `skill_id` | int | 权威技能标识（三档同名锁定档位）；0=仅名字（按名解析，永不回退 user 档） |
| `skill_pending` | string | 复制/市场应用/体验被剥离的个人技能原名（待目标仓重选） |
| `mode` | string | emit 等 |
| `next` | string | 下游节点（done 表示结束） |
| `handoff` | string | a2a/complete |
| `skip` | list | 跳过条件 |
| `enabled` | bool | 启用 |
| `engine_runtime_ids` | list | 限定引擎 |
## GET /api/scenes/plugins/{agent_type} — 节点可选插件（Issue #5461）

> scope（x-token-scope）：**dual**；会话 token 读按绑定仓库收窄。

> 场景节点「插件绑定弹窗」数据源：该 agent_type 的可选插件清单（市场搜索 + 档位过滤，
> 三档可见性）。CLI：`grape scenes plugins`（operation_id=`scenes_plugins_for_agent`，随 CLI 发版派生）。

| Path | `{agent_type}` string |
| 出参 | `{plugins: [{name, display_name, category, scope, source, installed...}]}` |
| 返回 | 200 |

## PATCH /api/scenes/{scene_id}/nodes/{node_id}/plugins — 设置节点插件（Issue #5461）

> scope（x-token-scope）：**user_only**。

> 整体替换单个场景节点绑定的插件清单（覆盖语义；带 `repo` 上下文）。校验：节点存在（404）、
> 用户对目标仓库的写权限（`check_repo_access`，403 非成员）；变更落审计
> （`scene_node_plugins_set`，操作者+节点+清单）。CLI：`grape scenes node plugins`
> （operation_id=`scenes_node_plugins_set`，随 CLI 发版派生）。

| Path | `{scene_id}`、`{node_id}` |
| 入参 | `{plugins: [name...], repo?}` |
| 出参 | `{ok, node: {...}}` |
| 返回 | 200；403 非本仓成员；404 场景/节点不存在 |

---

## POST /api/scenes/skill-scope-repair — 批量修复场景技能 scope 冲突（Issue #6499）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）
> CLI：未开放（内部 Web 端点，operation_id=`scenes_skill_scope_repair`）。

修复仓库活跃场景中引用 user 级技能的节点：`mode=copy` 先把个人技能复制为仓库技能再保留引用，
`mode=unbind`（默认）清空不匹配引用并把原名写入 `skill_pending`。环境类冲突（scope_lookup_error 等）不自动改写。
`dry_run=1` 返回计划动作但不写入。写操作落审计（`scene_skill_scope_repair`）。

| Query | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `repo` | string | ✅ | 仓库（`owner/repo`），调用者须托管该仓库 |
| `mode` | string | 否 | `unbind`（默认）/ `copy` |
| `limit` | int | 否 | 检查场景上限（默认 200，≤1000） |
| `dry_run` | bool | 否 | 只读预览（默认 false） |

| 出参 | `{"repo", "mode", "dry_run", "checked_scenes", "repaired_scenes", "total_actions", "scenes": [{scene_id, scene_name, actions}], "note"}` |
| 返回 | 200；400（缺 repo / mode 非法）；403（无权修复该仓库） |

## POST /api/scenes/{scene_id}/custom-env/detect

> scope（x-token-scope）：**dual**（`grape_`/JWT/`tk_`，会话 token 不跨仓）。

从场景节点绑定的技能识别「用户必填的自定义配置项」，异步执行并返回可轮询路由。
用户凭据未显式传 `repo` 时按场景归属解析作用域；任务状态存共享表，多实例可见。

| Query | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `repo` | string | 否 | 仓库（`owner/name` 或 `gitcode:owner/name`） |
| `lang` | string | 否 | 提示语言：`zh`（默认）\| `en` |

出参：`202 {"job_id", "status":"running", "ttl_seconds", "route": {"method":"GET", "path", "query"}}`。
失败语义：场景不存在 / 不属于当前仓库按场景错误码返回；跨主体轮询返回 `403 job_forbidden`。

## GET /api/scenes/{scene_id}/custom-env/detect/jobs/{job_id}

> scope（x-token-scope）：**dual**（`grape_`/JWT/`tk_`，会话 token 不跨仓）。

轮询识别任务结果。任务按 `scene_id` + `job_id` + 调用者凭据主体（会话凭据按 session、用户凭据按用户 id）定位。

| 出参 | 说明 |
|------|------|
| `{status: running|done|error|expired, items?, skipped?, count?, trace?, error?, expired_at?, ttl_seconds?}` | TTL env 驱动（未设=禁用）；过期返回结构化 `status=expired`（含 `expired_at`/`ttl_seconds`），与不存在区分 |
| `404 job_not_found` | job_id 不存在或已超过墓碑保留窗口 |
| `403 job_forbidden` | 不同凭据主体查询同一 job |

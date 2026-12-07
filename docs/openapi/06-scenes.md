# Scenes 场景接口（/api/scenes）

> 对外公开，认证：`get_current_user_or_api_key`。
> scope（x-token-scope）：`GET /api/scenes`（list）= **dual**（唯一例外：VOD 技能用 session 调，
> 故意不归 D 类，见 `docs/weekly-03/token-scope-classification-design.md`）；其余（管理/市场/应用/体验等） =
> **user_only**（`grape_` API Key / JWT；`tk_` → 403）。

## GET /api/scenes — 场景列表

> scope（x-token-scope）：**dual**（`grape_` API Key / JWT / `tk_` 会话 token 均可）。
> CLI：`grape scenes list`（operation_id=`scenes_list`，命令名 ≠ 路径，见 README「CLI 命令映射」）。

| Query | `repo`（可选；带 repo 时返回仓库级场景，否则 official） |
| 出参 | 可用场景数组 |
| 返回 | 200 |

---

## POST /api/scenes — 创建场景

> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（CreateSceneRequest）：`{scene_id, name, description, scope: "repo"|"user", nodes: [SceneNodeInput], icon}`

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

| Path | `{owner}` `{repo}` |
| 出参 | `{"ok": true, ...}` |
| 返回 | 200；400 |

---

## GET /api/scenes/check-name — 校验场景名
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `name`（必填）、`scope`（必填，user/repo）、`repo`（可选）、`exclude_id`（可选） |
| 出参 | `{"available": bool, ...}`（同 scope+用户+仓库名唯一） |
| 返回 | 200 |

---

## GET /api/scenes/with-pipeline — 场景列表（含流水线）
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | `repo`（可选） |
| 出参 | `[{scene_id, name, description, display_name, nodes, onboarding, is_active}]` |
| 返回 | 200 |

---

## GET /api/scenes/market/categories — 场景市场分类
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| 出参 | `[{id, name, slug, icon, order_num}]` |
| 返回 | 200 |

---

## GET /api/scenes/market — 场景市场列表
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Query | 参数 | 类型 | 必填 | 说明 |
|------|------|------|:---:|------|
| `q` | string | 否 | 关键字 |
| `category_id` | int | 否 | 分类 id |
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

> 格式 jpg/png/webp/gif/svg，大小 ≤ 2MB；产生临时文件（自定义有效期）。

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
| 出参 | `{"message", "scene_id", "credential_required": [...], "cleared_skills": [{node_id, skill, owner}]}` |
| 返回 | 200；400（技能/绑定冲突）；409（同仓库同名场景） |

> 每次 apply 都创建独立的仓库级场景（`scene_id=custom-*`）；同一市场模板可在同一仓库重复应用，各自生成新场景，`market_scene_id` 仅作来源标记；只有场景名在同一仓库已存在时返回 409。

---

## POST /api/scenes/market/{market_id}/experience — 体验市场场景
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{market_id}` |
| 出参 | `{"ok": true, ...}` |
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
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{scene_id}` |
| 出参 | `{scene_id, name, nodes, available_nodes, valid_targets, onboarding, ...}`（`nodes`=场景定义全量，含 disabled/unresolvable 节点；可投递目标一律取 `valid_targets`（与 POST /api/a2a 接受集合一致），`available_nodes` 仅展示可用性，Issue #3582） |
| 返回 | 200；404 |

---

## GET /api/scenes/skills/{agent_type} — Agent 可用技能
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

| Path | `{agent_type}` |
| 出参 | 技能数组 |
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
| 出参 | `{work_branch: "main", custom_fields: [{key, value}]}` |
| 返回 | 200；404 |

## PUT /api/scenes/{scene_id}/advanced-options — 保存高级选项
> scope（x-token-scope）：**user_only**（`grape_` API Key / JWT；`tk_` → 403）

请求头：`Content-Type: application/json`

请求体（AdvancedOptionsRequest）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `work_branch` | string | 否 | 工作分支（默认 main） |
| `custom_fields` | list | 否 | 自定义 key:value 数组 `[{key, value}]` |

| Path | `{scene_id}` |
| 出参 | `{"ok": true}` |
| 返回 | 200；400；404 |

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
| `skill` | string | 技能 |
| `mode` | string | emit 等 |
| `next` | string | 下游节点（done 表示结束） |
| `handoff` | string | a2a/complete |
| `skip` | list | 跳过条件 |
| `enabled` | bool | 启用 |
| `engine_runtime_ids` | list | 限定引擎 |

## POST /api/scenes/{scene_id}/custom-env/detect

从场景节点绑定的技能识别「用户必填的自定义配置项」。只读，结果按技能内容哈希缓存。

- Query：`repo`（`owner/name` 或 `gitcode:owner/name`，可省略，按会话上下文解析）；`lang`（`zh` | `en`，填写提示语言，默认 `zh`）
- 响应（两段式）：`POST` → `202 {job_id, status:"running"}`；`GET /api/scenes/{scene_id}/custom-env/detect/jobs/{job_id}` → `{status: running|done|error, items?, skipped?, count?, trace?, error?}`
  - `items[]`：`{name, fill, example, placeholder, scope[], skill_id, skill, source}`；`source=declared` 表示来自技能声明，`fill`/`placeholder` 已按 `lang` 本地化，前端负责拼「请填入：」前缀
  - `skipped[]`：平台注入或脚本内部变量，附 `kind`
  - `trace`：`{skills, contract_hits, llm_calls, llm_ms, cache_hits, declared_hits, llm_errors, partial_failures, model}`
- 该端点仅服务前端交互，不纳入 grape CLI 开放能力。
- 鉴权：`repo` 经 `_resolve_scene_repo_key` 解析后按仓库归属校验（会话 token 不允许跨仓）。
- 失败语义：任务状态 `error`（模型不可用/无 key/网关不通），前端回退到本地正则；部分技能失败时 `trace.llm_errors>0`，不会静默当作「无需填写」。
- 任务状态存 `grape_t_scene_custom_env_jobs`，多 worker 共享；TTL 10 分钟；轮询需通过仓库归属校验，且 job 绑定创建时的 `scene_id` 与用户，跨场景/跨用户按 404 处理。

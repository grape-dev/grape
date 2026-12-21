# Plugins 插件运行面（/api/plugins、/api/plugin-market/convert）

> 控制台「引擎详情插件面板」与「无代码生成向导」的运行面接口（Issues #5490/#5509/#5518）。
> scope（x-token-scope）：除 convert 为 `dual` 外，本组端点均为 `user_only`（组织成员/登录用户）。
> 跨仓边界（PR #2871 A9/CS5-15）：带 `repo` / `repo_key` 的读写在服务端校验**仓库成员身份**
> （`check_repo_access`，非成员 403）；与写路径 `_require_repo_scope_access` 同一口径。
> 市场目录/上传/版本族接口（`GET /api/plugins` 列表、`/by-id/*`、`/upload`、`/validate-*`）
> 属供给侧门面，另见 `docs/plugin-install-fact-source.md`；本文件只登记运行面。
> CLI：命令名由契约 `operation_id` 派生（如 `plugins_install_requests_list` → `grape plugins
> install-requests`），随 grape CLI 发版刷新（A2：本 PR 新端点的 CLI 开放面见 PR #2871 待决策清单）。

## GET /api/plugins/installed — 已装插件清单（三档合并）

> scope：dual

> 返回 org 全量 + repo 档（带 `repo` 参数时本仓）+ user 个人档合并清单（Issue #5509）。
> `repo` 参数需为调用者可见仓库（成员校验，403 拒非成员）。

| 出参 | `{plugins: [{name, version, display_name, scope, owner_id, status, source, market_plugin_id, bundled_skills...}]}` |
| 返回 | 200；403 非本仓成员 |

## POST /api/plugins/install — 安装插件

> scope：user_only

> 安装市场/清单插件到指定档位。`scope=repo` 必须传 `repo` 且要求**本仓成员**（非成员 403）；
> `scope=user` 仅本人可见；`org` 档不接受写入（400）。

| 入参 | `{name, version?, scope?, repo?, manifest?}` |
| 出参 | `{ok, plugin: {...}}` |
| 返回 | 200；400 清单校验失败；403 非本仓成员 |

## GET /api/plugins/agent-defaults — Agent 类型默认插件

> scope：user_only

> 按 agent_type 返回默认插件清单（`defaults: [{agent_type, plugins}]`）。返回 200。

## GET /api/plugins/install-requests — 缺件安装队列（读）

> scope：user_only

> 控制台引擎面板「排队态」渲染（Issue #5490）。过滤参数：`repo_key` / `runtime_id` / `plugin_name`，
> 最新在前，上限 500 条。**成员校验（PR #2871 A9）**：带 `repo_key` 必须是该仓库成员（403）；
> 空 `repo_key` 时按**调用者可见仓库集合**收敛（不再全表可读）。

| 出参 | `{requests: [{plugin_name, version, source, runtime_id, repo_key, agent_type, status, created_at, updated_at}], total}` |
| 返回 | 200；403 非本仓成员 |

## POST /api/plugins/install-requests — 缺件安装请求（入队）

> scope：user_only

> 控制台「请求安装」入口：缺件插件批量入统一确认队列（source=console；幂等：同插件同仓同
> runtime 的 queued 行去重回 `deduped`）。**成员校验（A9）**：`repo_key` 非空时必须是该仓库
> 成员（403），防跨仓队列污染。队列不可用时**不阻塞**控制台（200 + `submitted: false` 降级）。

| 入参 | `{plugins: [name...], reason?, repo_key?, agent_type?, runtime_id?}` |
| 出参 | `{queued, deduped, submitted, channel}` |
| 返回 | 200；403 非本仓成员 |

## PUT /api/plugins/{name}/status — 启用/停用插件

> scope：user_only

> 注册表状态机 installed↔disabled（Issue #5490：停用=从能力注入剔除、不卸载；启用不重装）。
> `scope=repo` 时要求本仓成员（`_require_repo_scope_access`，403）。非法状态/不存在 → 400/404。

| 入参 | `{status: "installed"|"disabled", scope?, repo?}` |
| 出参 | `{ok, plugin: {...}}` |
| 返回 | 200；400/404；403 非本仓成员 |

## GET /api/plugins/{name} — 插件详情（带档位上下文）

> scope：dual

> 可选 `repo` 参数提供档位上下文（org/repo/user 三档同名行的精确解析，Issue #5509）；
> `repo` 非空时成员校验（403 非成员）。

| 出参 | `{name, version, display_name, description, scope, owner_id, status, bundled_skills, ...}` |
| 返回 | 200；403；404 |

## GET /api/plugins/{name}/skills — 捆绑技能清单

> scope：dual

> 返回插件捆绑技能与技能市场行关联（标注态）。`repo` 上下文与成员校验同上。

| 出参 | `{skills: [{skill_name, source, market...}]}` |
| 返回 | 200；403；404 |

## GET /api/plugins/{name}/credentials — 凭据声明键查询

> scope：dual

> 返回该插件已配置的凭据键名与完整性（**只回键名，不回值**；与 /api/credentials 同隐私口径）。

| 出参 | `{configured_keys: [...], complete: bool}` |
| 返回 | 200；403；404 |

## POST /api/plugins/{name}/credentials — 保存插件凭据

> scope：user_only

> 写该插件的凭据键值（入私有凭据库，不落明文日志）。返回 `{ok}`，200。

## DELETE /api/plugins/{name} — 卸载插件

> scope：user_only

> 按档位卸载：`scope=repo` 要求本仓成员（403）；`scope=user` 仅本人。默认按名兼容路径
> 会移除同名可见行（org 档需管理员）。返回 `{ok}`；400/404；403。

## POST /api/plugin-market/convert — 无代码生成向导（预览转换）

> scope（x-token-scope）：dual

> 三源生成插件包预览（Issue #5518）：`source_type=openapi_url`（OpenAPI 文档 URL 远程抓取）/
> `mcp_url`（MCP Streamable HTTP 端点 tools/list 发现）/ `skill_id`（现有技能包转换）→
> 返回生成的 B1 manifest + A1 plugin.json + 文件清单 + 预览告警 + 包字节。**纯预览语义**：
> 不入库、不落盘；上架仍走 `validate-package` + `plugins/upload` 链。
> 远程抓取约束：仅 https（明文 http 拒止）、私网/环回/链路本地拒止（SSRF 钉定 IP 连接）、
> 超时 10s、响应体上限 2MB、3xx 不跟随；出站调用记录脱敏日志（URL+状态码+字节数+耗时）。
> 结构化失败统一 4xx（`PluginGenerationError`：check/code/path/reason/hint）。

| 入参 | `{source_type: "openapi_url"|"mcp_url"|"skill_id", source, overrides?{name,display_name,category,description,commands}}` |
| 出参 | `{manifest, plugin_json, files, warnings, package_bytes}` |
| 返回 | 200；4xx 源/文档/SSRF 类结构化错误 |


---

### DELETE /api/plugins/by-id/{plugin_id} — 删除插件登记（operationId: plugins_market_delete）

> scope：user_only（会话 `tk_` → 403，`require_no_session_token`）。按插件 id 删除市场登记（软删——`status=revoked` 留痕，台账保留）。

| 入参 | `{plugin_id}` |
| 出参 | `{"message": str, "plugin_id": str, "status": "revoked"}` |
| 返回 | 200；404 插件不存在；409 已 revoked 重复删 |

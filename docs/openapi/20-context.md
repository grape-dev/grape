# Context Interface (ACI)

> Agent Context Interface 的 HTTP 面。服务对象是任务运行时中的 Agent 与人工审阅者，
> 提供版本化、内容寻址、带权限与脱敏门的上下文读/写/治理操作。
> 契约版本协商：请求可带 `X-ACI-Version`、`X-Context-API-Version` 或查询参数
> `api_version`，缺省为 `v1`；不支持的取值返回 400 `UNSUPPORTED_ACI_VERSION`。
> 每个响应都带 `X-ACI-Version`。
> 设计参考：`docs/10-design/grape-context/design.md`。

## 通用约定

- scope 形如 `repo:gitcode:owner/repo`（仓库通过 scope 归一）或 `org:<org_id>`（组织 scope）；所有读写都带 `scope`。
- 认证：`get_current_user_or_api_key`，`x-token-scope=dual`（用户 JWT / API Key / 会话 token）。
- `clearance` 取 `priv` / `team` / `org`，缺省 `team`；服务端按主体身份、仓库/组织成员关系与仓库关联组织收紧。
- 读操作未传 `version` 时先解析当前发布版本，再按同一读门读取。
- 所有错误统一 `{"detail":{"code","error_code","message"}}`；权限或不可见一律返回同一
  NotFound / Denied，不泄露对象是否存在。
- 写操作都带 `idem_key`：同键同载荷重放返回已记录版本；同键不同载荷返回 409
  `CONTEXT_CONFLICT`。`base` 是调用方观察到的版本，用于检测并发覆盖。

## GET /api/context/scopes — 列出当前主体可读的已发布 scope（宿主发现接口，分页，operation_id=context_scopes）

> scope：dual；不属于 ACI-C 标准操作，由宿主按请求者成员关系过滤。

| 入参 | 查询参数：`kind?`（`repo`/`org`）、`cursor?`（不透明分页游标）、`limit?`（默认 50，最大 200） |
| 出参 | `{items: [{scope, kind, current_version, ceiling}], next_cursor, has_more}`；只返回 `current_version` 非空的 scope，按 `scope` 升序键集分页 |
| 返回 | 200；400 `INVALID_CURSOR` / `INVALID_SCOPE_KIND` / `IDENTITY_REQUIRED` |

## GET /api/context/capabilities — 引擎能力（operation_id=context_capabilities）

> scope：dual

| 出参 | `{api_version, supported_versions, hcap, views, visibilities, max_budget, max_search_limit}` |
| 返回 | 200 |

## POST /api/context/resolve — 解析当前发布版本（operation_id=context_resolve）

> scope：dual

| 入参 | `{scope, purpose?, clearance?}` |
| 出参 | `{scope, current_version, ceiling}`；无发布版本时 `current_version=null` |
| 返回 | 200 |

> 若调用方是会话 token，解析到的版本会写回任务记录（write-once）以便复现。

## POST /api/context/ceiling — 设置 scope 可见性上限（operation_id=context_ceiling_set）

> scope：dual；需要 `repo.context.review` 权限，非审阅者 403。

| 入参 | `{scope, ceiling, purpose?, clearance?}`；`ceiling` 取 `priv`/`team`/`org` |
| 出参 | `{scope, ceiling}` |
| 返回 | 200；403 `CONTEXT_DENIED`；400 `INVALID_CEILING`（非法值）、`CONTEXT_INVALID`（低于当前版本任一制品的 visibility，状态不变） |

> 只修改 scope ceiling，不改变已发布版本的 manifest ceiling；读/搜索取两者中更严格者。当前版本存在高于新 ceiling 的制品时返回 400，需先通过发布新版本、retire 或 redact 降级这些制品。

## GET /api/context/read — 读取单个上下文制品（operation_id=context_read）

> scope：dual

| 入参 | 查询参数：`scope`、`unit_key`、`view`（`index`/`summary`/`overview`/`source`/`evidence`/`aggregate`）、`version?`、`purpose?`、`clearance?` |
| 出参 | `{version, artifact, content}`；`artifact` 含 `{unit_key, view, visibility, status, content_hash}`；文档内容为文本，非 UTF-8 时按 base64 |
| 返回 | 200；404 `CONTEXT_NOT_FOUND` |

## GET /api/context/search — 搜索可读制品（operation_id=context_search）

> scope：dual

| 入参 | 查询参数：`scope`、`version?`、`q`（省略时列出可读 unit，受 `limit` 与 `max_search_limit` 限制；按 `unit_key` 前缀与内容词匹配并优先返回摘要类 view；`q=<unit_key>` 返回该 unit 的所有 view）、`unit_key_prefix?`（限定 `unit_key` 前缀，如 `issue:`、`knowledge:`，可与 `q` 组合）、`limit`（默认 20，须 ≥ 0；0 返回空）、`purpose?`、`clearance?` |
| 出参 | `{version, items: [artifact, ...]}`，item 含 `{unit_key, view, visibility, status, content_hash}`；每个命中的 unit 只返回一个代表 view（summary、overview、index、aggregate、evidence、source 依次优先），`q=<unit_key>` 时返回该 unit 的全部 view；无版本时 `{version: null, items: []}` |
| 返回 | 200；422（`limit` 为负） |

## GET /api/context/assemble — 按预算聚合可读制品（operation_id=context_assemble）

> scope：dual

| 入参 | 查询参数：`scope`、`version?`、`budget`（默认 8，须 ≥ 0；0 返回空）、`purpose?`、`clearance?` |
| 出参 | `{version, items: [artifact, ...]}`，item 含 `{unit_key, view, visibility, status, content_hash}`；按搜索顺序取至多 `budget` 条（每个 unit 一个代表 view），不做排序或合成 |
| 返回 | 200；422（`budget` 为负） |

## GET /api/context/navigate — 沿显式边遍历（operation_id=context_navigate）

> scope：dual

| 入参 | 查询参数：`scope`、`start`、`version?`、`max_hops`（默认 1，须 ≥ 0；超过 `Capabilities.hcap` 返回空）、`purpose?`、`clearance?` |
| 出参 | `{version, items: [{unit_key, hops}]}`；沿 manifest 显式边只经过可见 unit，返回 `0..max_hops` 每个跳数边界内可达的可见 unit，`hops` 为该边界跳数；未知版本返回空 |
| 返回 | 200；422（`max_hops` 为负） |

## GET /api/context/cite — 制品的引用与主张（operation_id=context_cite）

> scope：dual

| 入参 | 查询参数：`scope`、`unit_key`、`view`、`version?`、`purpose?`、`clearance?` |
| 出参 | `{version, items: [{claim: {id, state, statement, evidence}}], citations: [{id, source_ref, source_hash, verified}]}`；`items[].claim.evidence` 列出该 claim 引用的 citation id，顶层 `citations` 是这些引用的去重合集；`statement` 取自同 unit 的 `evidence` view（不可读或缺失时为空串） |
| 返回 | 200；404 `CONTEXT_NOT_FOUND`（未知 unit/view 或不可读）；可读但无 claim 时返回 200 且 `items=[]` |

## GET /api/context/materialize — 物化制品字节（operation_id=context_materialize）

> scope：dual

| 入参 | 查询参数：`scope`、`unit_key`、`view`、`content_hash`、`version?`、`purpose?`、`clearance?` |
| 出参 | 二进制正文（`application/octet-stream`），校验哈希与脱敏集 |
| 返回 | 200；404 `CONTEXT_NOT_FOUND` |

## GET /api/context/changes — 列出版本变化（operation_id=context_changes）

> scope：dual

| 入参 | 查询参数：`scope`、`since_version`（默认 0）、`purpose?`、`clearance?` |
| 出参 | `{scope, since_version, versions: [...]}` |
| 返回 | 200 |

## POST /api/context/stage — 暂存内容寻址字节（operation_id=context_stage）

> scope：dual；ACI-P protocol primitive，仅引擎或持协议凭据的 producer 可调用；普通用户 / API Key / agent 会话调用返回 403 `CONTEXT_DENIED`。

| 入参 | `{scope, content, encoding?（text/base64，默认 text）, purpose?, clearance?}` |
| 出参 | `{content_hash, scope, principal, duplicate}` |
| 返回 | 200；400 `CONTEXT_INVALID`；413/400 内容超限 |

> 暂存只写内容与暂存记录，不产生版本，也不改变读结果；发布前必须已在本 scope 内暂存。

## POST /api/context/upload — 上传文档为一个上下文单元（operation_id=context_upload）

> scope：dual

| 入参 | `{scope, unit_key, title?, content, encoding?（text/base64）, visibility?（priv/team/org，默认 team）, purpose?, clearance?, idem_key?}` |
| 出参 | `{outcome, version, detail}`（成功 `outcome=ok`） |
| 返回 | 200；403 `CONTEXT_DENIED`；400 `CONTEXT_INVALID`（超过 scope 上限或 clearance）；409 `CONTEXT_CONFLICT` |

> 幂等键覆盖 unit_key、content_hash、visibility、title、scope；改变 visibility 视为新操作。

## POST /api/context/publish — 发布清单（版本化写出口，operation_id=context_publish）

> scope：dual；ACI-P protocol primitive，仅引擎或持协议凭据的 producer 可直接调用完整清单；普通用户 / API Key / agent 会话调用返回 403 `CONTEXT_DENIED`，人工写入走 `upload`。

| 入参 | `{scope, base?, idem_key, content_hash, manifest, purpose?, clearance?}`；`manifest` 为完整清单对象，`content_hash` 必须等于该清单的规范内容哈希 |
| 出参 | `{outcome, version, detail}` |
| 返回 | 200；403 `CONTEXT_DENIED`；400 `CONTEXT_INVALID`；409 `CONTEXT_CONFLICT`（base/version 不匹配、清单非法） |

> 发布要求 `base == current`、`manifest.version == next`、`manifest.scope == scope`、
> 清单 ceiling 与 scope 一致且格式完整；成功写入不可变版本并推进 current_version。
> 完整快照替换必须显式给出调用方观察到的 `base`，服务端不会用当前版本兜底。

## POST /api/context/retire — 退役上下文单元（operation_id=context_retire）

> scope：dual；需要 `repo.context.write`；不能退休由已注册 ContextKind 拥有的 unit namespace（非协议服务主体返回 403 `CONTEXT_DENIED`）。

| 入参 | `{scope, base?, idem_key, unit_key, purpose?, clearance?}` |
| 出参 | `{outcome, version, detail}` |
| 返回 | 200；错误码同 publish |

## POST /api/context/redact — 跨版本脱敏内容哈希（operation_id=context_redact）

> scope：dual；高影响操作，需先取得审批并使用 `approval_id`。

| 入参 | `{scope, base?, idem_key, content_hash, approval_id?, reason?, purpose?, clearance?}` |
| 出参 | `{outcome, version, detail}` |
| 返回 | 200；错误码同 publish |

> 脱敏记入只追加台账并发布新版本，命中的 `active` 制品状态置 `redacted`（`retired` 不变），该哈希在全部版本的
> 读、搜索、导航、物化中不可见。当前及历史已发布 manifest 均不含该 hash 返回 400，已在脱敏集返回 409；成功时在同一事务内消费审批。

## POST /api/context/restore-redaction — 恢复脱敏（operation_id=context_restore_redaction）

> scope：dual；高影响操作，需另一份审批。

| 入参 | `{scope, base?, idem_key, content_hash, approval_id?, reason?, purpose?, clearance?}` |
| 出参 | `{outcome, version, detail}` |
| 返回 | 200；错误码同 publish |

> 只把 `redacted` 制品恢复为 `active`；已 `retired` 的制品保持 `retired`，不会随恢复脱敏复活。

## POST /api/context/claim-state — 转换主张状态（operation_id=context_claim_state）

> scope：dual；恢复到 `active` 需审批。

| 入参 | `{scope, base?, idem_key, claim_id, state, content_hash?, target_hash?, approval_id?, reason?, purpose?, clearance?}` |
| 出参 | `{outcome, version, detail}` |
| 返回 | 200；400 `INVALID_CLAIM_STATE`；其余同 publish |

> 允许的状态迁移由 ACI 规则约束；非法迁移返回 400，不改变已发布版本。

## POST /api/context/approvals/request — 发起审批（operation_id=context_approval_request）

> scope：dual

| 入参 | `{scope, action?（redact/claim_state/restore_redaction）, approval_id?, target_hash?, purpose?, clearance?}` |
| 出参 | `{approval_id, action, scope, target_hash, requester, approver, state}` |
| 返回 | 200；403 `CONTEXT_DENIED`（无写权限）；400 非法 action |

> `approval_id` 全局唯一；同 id 不同 requester/scope/action/target_hash 返回 400；请求方与审批方必须是不同主体。

## POST /api/context/approvals/approve — 通过审批（operation_id=context_approval_approve）

> scope：dual；需要 `repo.context.review`，请求方自批 403。

| 入参 | `{scope, approval_id, purpose?, clearance?}` |
| 出参 | `{approval_id, state, approver}` |
| 返回 | 200；403 `CONTEXT_DENIED`；404 `APPROVAL_NOT_FOUND` |

## POST /api/context/approvals/reject — 驳回审批（operation_id=context_approval_reject）

> scope：dual；需要 `repo.context.review`。

| 入参 | `{scope, approval_id, purpose?, clearance?}` |
| 出参 | `{approval_id, state}` |
| 返回 | 200；403 `CONTEXT_DENIED`；404 `APPROVAL_NOT_FOUND` |

## POST /api/context/approvals/expire — 过期审批（operation_id=context_approval_expire）

> scope：dual；`pending` 或 `approved` 可过期，已消费/已拒绝不可。

| 入参 | `{scope, approval_id, purpose?, clearance?}` |
| 出参 | `{approval_id, state}` |
| 返回 | 200；403 `CONTEXT_DENIED`；404 `APPROVAL_NOT_FOUND` |

> 审批只在 `approved`、审批人与请求人不同、动作/scope/目标哈希匹配且未消费时生效；
> 成功的脱敏/恢复/状态转换会在同一事务消费它，不允许重放。

## GET /api/context/audit — 写尝试审计（operation_id=context_audit_list）

> scope：dual；需要 `repo.context.review`，非审阅者返回空列表。

| 入参 | 查询参数：`scope`、`limit`（默认 100，最大 500）、`purpose?`、`clearance?` |
| 出参 | `{items: [{actor, action, scope, purpose, base_version, new_version, idem_key, outcome, approval_id, reason}]}` |
| 返回 | 200 |

## GET /api/context/access — 读访问账本（operation_id=context_access_list）

> scope：dual；需要 `repo.context.review`，非审阅者返回空列表。

| 入参 | 查询参数：`scope`、`limit`（默认 100，最大 500）、`purpose?`、`clearance?` |
| 出参 | `{items: [{actor, operation, scope, purpose, version, outcome, unit_key, view, query, result_count, content_hash}]}`；`operation` 为 resolve/read/search/assemble/navigate/cite/materialize/changes，`outcome` 为 found/empty/not_found |
| 返回 | 200 |

> 每次 ACI-C 读操作追加一条访问记录（只追加），用于后续优化热点单元、未见单元、拒绝分布与版本钉住情况。

## GET /api/context/verify — 校验已发布版本（operation_id=context_verify）

> scope：dual；需要 `repo.context.review`，非审阅者返回 `exists=false`。

| 入参 | 查询参数：`scope`、`version`、`purpose?`、`clearance?` |
| 出参 | `{scope, version, exists, well_formed, manifest_hash_matches, redacted_hashes}` |
| 返回 | 200 |

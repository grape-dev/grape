# Spec: Issue #5231 — 关联 GitCode 组织后看不到组织下全部代码仓

> 目标分支：`arch-weekly-11-yaw`；需求来源：Issue #5231（用户反馈后台 id 21348，Spec v2）。

## 1. 背景

- 用户 168 于 2026-12-01 14:29 作为 owner 加入 GitCode 组织 `AIDevSpace`
  （org_id=`80db4729-a24b-4f34-86a6-c82f7464aab3`，slug=`aidevspace`）。
- 该组织已关联仓库 `gitcode:AIDevSpace/aidevspace`（provision_status=ready）。
- `grape_t_org_repo_map` 中该组织仅 1 条映射，`user_repos` 中 owner=`AIDevSpace`
  的可见仓库达 248 行 → 247 个组织仓在工作台不可见、无法关联。

## 2. 现状链路（实测）

| 环节 | 现状 | 缺口 |
| --- | --- | --- |
| 组织仓库地图 `grape_t_org_repo_map` | 仅在「已关联仓库被分析」时由 `analyze_repo/analyze_all` 写入，来源是 `managed_repos` | 从未枚举该组织的 VCS 命名空间，未关联的仓库永远不在地图里 |
| 可关联清单 `GET /api/orgs/{id}/repos/available` | 只返回 `managed_repos ∩ user_repos` 的**已托管**仓库 | 组织下未托管的仓库不出现，用户以为是权限/平台问题 |
| 组织关联流程 `org_provision` | 只建/绑 1 个组织仓库 + 场景 + 分支 | 从不做组织仓库枚举，无「同步状态」可展示 |
| VCS 适配层 `VcsApiClient`/provider | 全部是「单仓」接口（分支/文件/PR） | 没有「列出某命名空间下全部仓库」的分页能力 |

## 3. 目标

1. 组织关联（含存量组织）时按分页枚举该组织 VCS 命名空间下的**全部可见仓库**，
   幂等落库 `grape_t_org_repo_map`；
2. 记录「本次同步的结果」：拉取数 / 合并数 / 是否分页截断 / 失败原因 / 同步时间，
   工作台据此区分「组织未同步」「组织下无可见仓库」「权限不足」；
3. 可关联清单接口合并「已托管可关联」+「组织可见」两部分，逐条标注可关联状态；
4. 重复同步幂等：不产生重复映射、不清空已有分析结果、不误删人工关联。

## 4. 非目标（Out of Scope）

- 不改 GitCode 平台接口；
- 不为 GitHub/GitLab/Gitee 新增组织仓枚举（保持既有抽象可扩展，本期只落 GitCode，
  其它平台返回结构化 `unsupported_provider` 原因，不伪造空列表）；
- 不重构仓库地图召回/摘要逻辑（`recall_targets`、`repo_map_summary`）；
- 不做「一键托管并关联」（托管仍走既有 `/api/repos/host` 能力；本期工作台对
  未托管仓库给出可执行提示与入口文案，见 §6）。

## 5. 技术方案

### 5.1 适配层：组织仓库分页枚举

- `src/domains/mgmt/user/repo_manager.py::fetch_org_repos(api_token, owner, page, per_page)`
  → GitCode `GET /api/v5/orgs/{owner}/repos?page=&per_page=`（分页字段 + total）。
- provider 端口：`RepoCapability.list_namespace_repos(...)`（默认 `unsupported_provider`），
  `GitCodeProvider` 委托 `repo_manager.fetch_org_repos`（D42/S62 既有委托形态）。
- 分页收敛：`page_size=100`（上游上限）、`max_pages=ORG_REPO_INVENTORY_MAX_PAGES`（默认 40
  → 4000 仓）；完成判定必须用上游 `total` 交叉校验（`len(repos) >= total`），
  不能只看「短页即止」（上游钳制 `per_page` 时短页仍可能没取完 → 继续翻页；
  仍未取满则 `partial` + `PAGE_SIZE_MISMATCH`，**不静默**）；触到 `max_pages`
  仍未取完 → `truncated=true` + `PAGE_LIMIT_TRUNCATED` 原因。

### 5.2 落库：`(org_id, repo_key)` 幂等登记

- `org_repo_map.ensure_repo_entries()`：已存在只刷新 `full_name`/`updated_at`，
  **保留** `purpose/domains/keywords/interfaces/confidence/summary_md/analyzed_at`；
  不存在则插入 `status='none'` 的空地图行（等关联后分析）。
- 唯一性由既有唯一索引 `idx_org_repo_map_org_repo(org_id, repo_key)` 保证；
  重复同步不新增行、不清空分析结果、不删除任何行。

### 5.3 同步状态：新表 `grape_t_org_repo_sync`

每个组织一行，记录 `provider/owner/status/reason/fetched/merged/truncated/pages/
synced_at/last_error`。状态取值：

`ok` / `partial` / `truncated` / `permission_denied` / `namespace_unresolved` /
`unsupported_provider` / `missing_credential` / `failed`。

- 建表走**注册式迁移**（版本 `202611280004`，kind=safe，domains=("mgmt",) + post_check），
  并在 `configs/table_ownership.json` 登记 owner=mgmt；模块内另有懒建表兜底（与
  `grape_t_org_repo_map`/`grape_t_org_repo_ai` 同形态）。

### 5.4 触发时机（新增 + 存量）

1. **新增**：`org_provision._provision_org_impl` 置 `ready` 后异步触发一次库存同步
   （失败只告警，不影响 provisioning 结果）。
2. **存量补全**：mgmt 进程的周期 sweep（`org_dispatch_sweep_loop`）每轮取少量
   `provision_status=ready` 且同步状态缺失/过期的团队组织，做一次补全同步
   （有界 `limit`、`min_age` 退避、进程内 in-flight 互斥）。
3. **只读补偿**：`GET /api/orgs/{id}/repos/available` 发现状态缺失/过期时触发后台同步
   （`?refresh=1` 同步等待一次），响应体带 `sync.pending`，避免首屏空列表无原因。
   `partial`/`permission_denied`/`failed`/`missing_credential`/`namespace_unresolved`
   等非新鲜状态按台账 `updated_at` 冷却（`ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS`，
   默认 300s）不再排后台同步——否则每次打开清单都会重打上游（`partial` 最多
   `max_pages` 页），放大调用量并撞限速；`?refresh=1` 仍同步穿透冷却。

### 5.5 展示：可关联清单

`GET /api/orgs/{id}/repos/available` 返回：

```jsonc
{
  "repos": [{
    "repo_key": "gitcode:AIDevSpace/DevSpaceConsole",
    "full_name": "AIDevSpace/DevSpaceConsole",
    "bound_here": false,     // 已关联到本组织
    "hosted": false,         // 已托管（managed_repos 有行）——不依赖调用者 user_repos
    "bindable": false,       // 可直接勾选关联（hosted && 未被其它组织占用 && 有访问权）
    "org_visible": true,     // 来自组织命名空间枚举
    "state": "unhosted",     // bound | bindable | hosted | hosted_other_org | unhosted
    "reason_code": "REPO_NOT_HOSTED"
  }],
  "inventory": {
    "status": "ok", "reason": "", "fetched": 248, "merged": 248,
    "truncated": false, "synced_at": "…", "pending": false,
    "counts": {"visible": 248, "hosted": 20, "bindable": 19, "bound": 1,
               "unhosted": 228, "hosted_other_org": 0}
  }
}
```

- **`hosted` 判定**：对清单里每个 `repo_key` 批量查 `managed_repos`（`get_managed_repo_bindings`），
  有行即 `hosted=true`。不能从 `list_bindable_repos`（调用者 `user_repos` ∩ 可关联）反推——
  已托管到其它团队组织、或已托管但调用者无 `user_repos` 行的仓库同样算已托管。
- **状态与原因码**：
  - `bound`：已关联到本组织；
  - `bindable`：已托管、未被占用、调用者可直接勾选；
  - `hosted_other_org` + `REPO_HOSTED_OTHER_ORG`：已被其它团队组织占用，提示先在源组织
    解绑/转移（去托管只会 `conflict`）；
  - `hosted` + `REPO_ACCESS_REQUIRED`：已托管但当前账号不在成员/管理员列表，先确认访问权限；
  - `unhosted` + `REPO_NOT_HOSTED`：真正未托管，提示先托管。
  `hosted_other_org`/`hosted` 两种状态均 `bindable=false`（前端按 `bindable` 禁用勾选）。
- 原字段（`bound_here`/`from_personal`/`is_org_repo`/`analysis_branch`…）保持不变（向后兼容）；
- 未托管仓在 UI 上不可勾选但**必须出现**，并给出「先托管再关联」的可执行提示；
- 组织下确实 0 个可见仓库时，`inventory.reason` 明确写 `ORG_NAMESPACE_EMPTY`
  （区分「未同步」与「确实没有」）。

### 5.6 运行参数与来源（数值登记）

| 参数 | 默认值 | ENV 覆盖 | 来源状态 |
| --- | --- | --- | --- |
| `page_size` | 100 | `ORG_REPO_INVENTORY_PAGE_SIZE` | 业务要求：上游 `per_page` 上限 |
| `max_pages` | 40 | `ORG_REPO_INVENTORY_MAX_PAGES` | 业务要求：100×40=4000 仓，覆盖当前最大组织 |
| TTL | 6h | `ORG_REPO_INVENTORY_TTL_SECONDS` | 业务要求：清单新鲜期 |
| 失败退避 | 300s | `ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS` | 业务要求：懒触发冷却期 |
| `ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS` | 1 | 同名 | **待测量**（undecided）：同步锁竞争 / 慢库压测 |
| `ORG_REPO_INVENTORY_BACKFILL_LIMIT` | 3 | 同名 | **待测量**（undecided）：sweep 周期与上游限速 |
| `ORG_REPO_INVENTORY_BACKFILL_MIN_AGE_SECONDS` | 600 | 同名 | **待测量**（undecided）：补全时效与上游限速 |
| `ORG_PROVISION_INVENTORY_SYNC_DELAY_SECONDS` | 2.0 | 同名 | **待测量**（undecided）：provisioning 落库可见性 |

说明：后四项是保守初值，不构成实测结论；测量完成前不得在评审/文档中按「实测值」引用。
前四项已由本 Spec 的业务口径定为明确要求（非实测）。

## 6. 风险与缓解

| 风险 | 影响 | 缓解 |
| --- | --- | --- |
| 大组织 248+ 仓分页 | 中 | 100/页、最多 40 页；截断显式上报 |
| 私有仓 token 权限不足 | 中 | 403 归类 `permission_denied`，保留已拉取部分并提示 |
| 同步阻塞请求 | 中 | 后台线程 + in-flight 互斥 + TTL（默认 6h） |
| 幂等破坏已有分析 | 高 | 只 UPDATE `full_name`，不重建行（单测覆盖） |
| 未托管仓不可选引发困惑 | 低 | 逐条 `state`/`reason_code` + 组织级 `reason` 文案 |

## 7. 验收标准

- [x] 关联 `AIDevSpace` 后可关联清单条目数与该组织命名空间可见仓库一致（248 级别）；
- [x] 存量映射缺失组织可经补全同步（sweep/首屏补偿）补齐 `org_repo_map`；
- [x] 分页/私有仓权限导致拉取不全时有明确原因，不出现无原因空列表；
- [x] 重复同步幂等（不重复映射、不清空分析结果、不删人工关联）；
- [x] 现有测试通过 + 新增测试覆盖分页枚举 / 权限不足 / 截断 / 幂等 / 补全 / 接口合并。
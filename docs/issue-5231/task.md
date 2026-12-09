# Task: Issue #5231 — 组织实施拆解

> 每个任务一个原子提交；`[ ]` 未完成，`[x]` 完成。

| # | 任务 | 交付物 | 验收 |
| --- | --- | --- | --- |
| T1 | 文档方案 | `docs/issue-5231/{spec,plan,task}.md` | 方案覆盖 AC 全部条目 |
| T2 | VCS 组织仓库分页枚举适配层 | `repo_manager.fetch_org_repos` + `RepoCapability.list_namespace_repos` + `GitCodeProvider` 覆盖 | 248 级仓库 3 页取全；4xx 分类上抛 |
| T3 | 同步状态表 | `_ORG_REPO_SYNC_DDL` + manifest + `migrations/org_repo_sync_table.py` + `db_setup` 注册 `202611280004` | 新装库/存量库都建表；post_check 缺列不盖章 |
| T4 | 地图幂等登记 | `org_repo_map.ensure_repo_entries` | 重复登记 `created=0`；`purpose/summary_md` 不被清空 |
| T5 | 库存模块 | `src/domains/mgmt/org_repo_inventory.py` | 枚举/落库/状态/懒触发/补全全链路可测 |
| T6 | 触发接入 | `org_provision` ready 后触发 + `org_dispatch.sweep` 补全 | 新增组织自动同步；存量组织被 sweep 补全 |
| T7 | 可关联清单接口 | `routes/org_repos.py::list_available_repos` 合并 + `inventory` 状态块 + `?refresh=1` | 未托管仓出现且 `bindable=false`；原因透出；原字段兼容 |
| T8 | 工作台前端 | shell picker + Vue picker + i18n | 未托管徽标/不可选；组织级原因提示；空列表有原因 |
| T9 | 测试 | `tests/mgmt/test_org_repo_inventory*.py` | 覆盖分页/权限/截断/幂等/补全/接口合并 |
| T10 | 自审查 + 门禁 | 五轴自审查、`check-arch.py`、相关 pytest | 全绿（存量已知红除外） |
| T11 | 交付 | PR（base `arch-weekly-11-yaw`）+ Issue 评论 + A2A QA | PR 关联 Issue #5231 |

## 影响面（机械检索）

- `org_repo_map`：`list_maps` 仅被 `list_repo_map` / `recall_targets` 使用，二者均以
  `list_org_repos`（`managed_repos`）为主表 → 新增的「已枚举未关联」地图行不会进入
  仓库地图面板与召回，不改变既有展示口径。
- `list_org_repos` / `count_org_repos`：口径不变（仍按 `managed_repos` 统计配额）。
- `/api/orgs/{id}/repos/available` 契约：只做**加字段**（`hosted/bindable/org_visible/
  state/reason_code` + 顶层 `inventory`），原字段与 operation_id 不变。
- 迁移号：基线（`arch-weekly-11-yaw` @ 619790beba）已占用至 `202611280003`，
  本次取 `202611280004`（登记前已 `git ls-remote` 核对基线尖端一致）。
## 实施记录（与初版方案的偏差）

1. **接口文件位置**：方案里写的是 `routes/repos.py`，实际组织仓库清单路由在
   `routes/org_repos.py::list_available_repos`（`operation_id=org_repos_available`），
   已按实际位置改造，未新增路由。
2. **未新增 HTTP 端点**：手动刷新复用现有 operation 上的**加性** query 参数
   `?refresh=1`（同步穿透 TTL），避免 `tests/api/test_openapi.py::EXPECTED_PUBLIC`
   与 `contracts/openapi_baseline.json` 的端点增减棘轮，也让 CLI/前端契约零破坏。
3. **落库走新增的 `ensure_repo_entries`**：原 `_upsert` 是 DELETE+INSERT 的整体重写，
   只适合「重新分析」；发现同步必须对既有地图行零破坏，故新增幂等登记函数
   （已存在只刷新变化的 `full_name`），`_upsert` 未改动。
4. **入仓生成物未重生成**：`src/api/frontend/shell/{help.html,openapi.json}` 由
   `tests/conftest.py` 的 session 夹具在跑测时重新生成，基线里这两份与当前代码本就
   存在无关漂移（如 `FeedbackBody`）；本次已 `git checkout` 还原，避免把无关契约漂移
   混进本 PR。契约新增的只有一个已存在 operation 的可选 query 参数，不触发端点棘轮。
5. **前端更新了入口**：shell（`js/pages/org_pipeline.js`）与 Vue（`app/src/views/Organizations.vue`）
   两个 picker 都做了「未托管徽标 + 不可勾选 + 组织级原因」，i18n 只落在
   `shell/locales/{zh,en}/organizations.json`（Vue 运行期复用同一份语言包）。

# Plan: Issue #5231 — 组织仓库全量枚举与可关联清单

> 依赖：`docs/issue-5231/spec.md`（Spec v2 + 实测现状）。

## 1. 设计落地顺序（按依赖自底向上）

```text
VCS 分页枚举适配层 (repo_manager.fetch_org_repos → provider.list_namespace_repos)
        ↓
同步状态表 grape_t_org_repo_sync（DDL + 注册式迁移 202611280004 + manifest）
        ↓
org_repo_map.ensure_repo_entries（幂等、保留分析字段）
        ↓
org_repo_inventory（discover / sync / state / lazy / backfill）
        ↓
org_provision（ready 后触发）+ org_dispatch sweep（存量补全）
        ↓
routes/org_repos 可关联清单合并 + 结构化 reason
        ↓
工作台前端（shell org_pipeline.js + Vue Organizations.vue + i18n）
```

## 2. 变更清单

| 文件 | 类型 | 内容 |
| --- | --- | --- |
| `src/domains/mgmt/user/repo_manager.py` | 修改 | 新增 `fetch_org_repos()`：GitCode 组织仓库分页（page/per_page/total，4xx 抛 `UpstreamAPIError`） |
| `src/domains/mgmt/vcs/base.py` | 修改 | `RepoCapability.list_namespace_repos()` 默认 `unsupported_provider`（fail-closed，不伪造空集） |
| `src/domains/mgmt/vcs/gitcode.py` | 修改 | 覆盖 `list_namespace_repos()`，委托 `_repos.fetch_org_repos`（D42/S62 委托形态） |
| `src/domains/mgmt/schema_ddl.py` | 修改 | 新增 `_ORG_REPO_SYNC_DDL` |
| `configs/table_ownership.json` | 修改 | `grape_t_org_repo_sync` → owner=mgmt |
| `src/domains/mgmt/migrations/org_repo_sync_table.py` | 新增 | `ensure_org_repo_sync_table()` + `verify_org_repo_sync_table()` |
| `src/api/db_setup.py` | 修改 | `register_migration(version="202611280004", name="create-org-repo-sync-table", kind="safe", domains=("mgmt",), …)` |
| `src/domains/mgmt/org_repo_map.py` | 修改 | 新增 `ensure_repo_entries()`（幂等登记，只刷 `full_name`） |
| `src/domains/mgmt/org_repo_inventory.py` | 新增 | 枚举 + 落库 + 状态 + 懒触发 + 存量补全 |
| `src/domains/mgmt/org_provision.py` | 修改 | ready 后 `schedule_inventory_sync(org_id)`（best-effort） |
| `src/domains/mgmt/org_dispatch.py` | 修改 | sweep 循环加 `backfill_org_inventories()`（有界） |
| `src/domains/mgmt/routes/org_repos.py` | 修改 | `GET /{org_id}/repos/available`：合并组织可见仓 + `inventory` 状态块 + `?refresh=1` |
| `src/api/frontend/shell/js/pages/org_pipeline.js` | 修改 | 勾选清单渲染未托管项徽标/不可选 + 组织级原因提示 |
| `src/api/frontend/app/src/views/Organizations.vue` | 修改 | 同上（Vue 侧 picker） |
| `src/api/frontend/shell/locales/{zh,en}/organizations.json` | 修改 | 新增文案键（未托管 / 同步原因 / 计数） |
| `tests/mgmt/test_org_repo_inventory.py` | 新增 | 分页/权限/截断/幂等/补全/状态 |
| `tests/mgmt/test_org_repo_inventory_api.py` | 新增 | 清单合并、未托管不可关联、原因透出、向后兼容 |

## 3. 关键实现约定

1. **枚举只读**：`fetch_org_repos` 只 GET；任何 4xx 转 `UpstreamAPIError`，由上层归类
   为 `permission_denied`(403) / `namespace_not_found`(404) / `upstream_error`。
2. **落库幂等**：`ensure_repo_entries` 全程单事务；`created/existing` 计数回传，
   重复调用 → `created=0`；绝不 `DELETE`。
3. **状态机**：`ok`（全部取到）/`partial`（取到但 truncated 或页内有失败页）/`failed`
   （首屏失败）/`permission_denied`/`namespace_unresolved`/`unsupported_provider`/
   `missing_credential`。`reason` 为人类可读中文 + `reason_code` 机器码。
4. **并发**：进程内 per-org `threading.Lock` + `_INFLIGHT` 集合，懒触发用
   `acquire(blocking=False)`，重复点击不放大上游调用。
5. **TTL**：默认 6 小时（`ORG_REPO_INVENTORY_TTL_SECONDS`）；`?refresh=1` 强制穿透。
6. **无会话 token 依赖**：组织 owner 的 provider token 走既有 `get_user_token_for`
   （`org_provision._resolve_repo_provider` 同源解析），无 token → `missing_credential`。

## 4. 测试计划（TDD，先红后绿）

| 用例 | 断言 |
| --- | --- |
| 分页枚举全量 | 3 页（100+100+48）→ `fetched=248`、`pages=3`、`truncated=False` |
| 分页上限截断 | `max_pages=2` + 满页 → `truncated=True`、`reason_code=PAGE_LIMIT_TRUNCATED` |
| 权限不足 | provider 抛 403 → `status=permission_denied`，已拉取部分保留（若有） |
| 不支持平台 | provider 返回 `unsupported_provider` → 状态透出，不落空推断 |
| 命名空间无法解析 | 无 org_repo_owner/org_repo_key → `namespace_unresolved` |
| 幂等 | 连续两次 sync → 行数不变、`purpose/summary_md` 未被清空 |
| 补全同步 | 只对缺状态/过期的 ready 组织入队，`limit` 生效 |
| 接口合并 | `repos` 含组织可见未托管项（`bindable=false`），`inventory.counts` 数字一致 |
| 空列表有原因 | 组织无可见仓 → `inventory.reason` 非空（`ORG_NAMESPACE_EMPTY`） |

## 5. 验证命令

```bash
python3 -m pytest tests/mgmt/test_org_repo_inventory.py tests/mgmt/test_org_repo_inventory_api.py \
  tests/mgmt/test_org_repo_picker.py tests/mgmt/test_org_manual_bind.py -q
python3 -m pytest tests/api/test_openapi.py tests/kernel/test_read_scope_allowlist.py -q
python3 -m pytest tests/api/test_migration_track_guard.py tests/api/test_migration_domains_match_ownership.py -q
python3 scripts/check-arch.py
```
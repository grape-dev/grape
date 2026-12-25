# Plan — Issue #6605 实现方案

## 根因链

1. **plugin 表**：迁移 `202612040006`（mgmt 域）给 `grape_t_plugin_registry` 补 `scope`/`owner_id`，但非 owner 库（runtime/insight 进程库）只有跨域**视图**（建视图时刻的列快照）或根本没有视图——`plugin_state._read_disabled_plugin_names` / `_hidden_plugin_names` / `_read_registry_plugins` 的 `visibility_sql` 引用 `scope`/`owner_id`（含 `r.scope` 别名），缺列 → 1054 → except 吞掉 → filters_ok=False → registry-only 降级，且逐请求 WARNING 刷屏。
2. **rc 表**：`grape_t_repo_credentials` owner=insight，但 `sync_domain_views.py` 的默认同步清单把它当 owner=runtime 同步（runtime 库无此基表 → SKIP），非 owner 库视图从未按 insight owner 重建；rc 行又从未回填 → `RepoBotToken` rc 恒 miss → 每次解析回落 managed_repos 历史列（`historical column fallback hit (rc miss)`）。
3. 启动自检只覆盖 identity 关系（#3897），无列级契约自检，同类漂移静默上线。

## 改动设计（按提交切片）

### S1 plugin_state 读侧守卫（runtime 域，直用 `src/domains/runtime/schema_probe.py`）

- 模块级每进程缓存：`_registry_scope_state ∈ {True, False}` + `_registry_scope_warned`。
- 首次读取前探测 `grape_t_plugin_registry` 的 `scope`/`owner_id`（`schema_probe.column_exists`，双方言）；缺列 → 一条 ERROR（表名/缺列/期望迁移 202612040006/修复命令 `domain_view_freshness.py --repair`），三个读函数（disabled/hidden/registry）不再发 SQL，disabled/hidden 返回 `None`（fail-closed，调用方既有 registry-only 降级链），registry 返回 `[]`。
- `visibility filters unavailable -> registry-only` 的 WARNING 由逐请求改为**每进程每原因一次**（缺列原因 vs 其它读取失败原因分开计数）。
- 探测异常（column_exists 探测失败按缺列口径，是既有契约）：同上缺列路径，不额外引入第二套探测。

### S2 token_resolver 读侧守卫（kernel，探测原语经端口下沉到 owner 域，零 kernel→domain import）

- **rc 探测**：insight public（rc 表 owner 域、读路径同一 `_any_cursor` 路由）新增 `repo_credential_schema_ready() -> dict`（relation kind + `id/repo_key/cred_type/value` 契约列探测，复用 `src.kernel.ddl_safety.table_columns` 双方言原语）；`contracts_wiring.PORT_TARGETS["tokens"]` 末位追加 `src.domains.insight.public` 候选（仅新增符号，既有符号解析次序不变）。
- kernel `token_resolver`：`_rc_schema_state()` 每进程缓存调用 `_tokens.repo_credential_schema_ready()`；`missing` → 一次 ERROR（表/列/期望迁移/修复命令）+ `_resolve_bot_token` 跳过 rc 查询（source 新增 `rc_schema_missing`，并入 `_UNCACHEABLE_SOURCES`，不自愈冻结）；端口未绑定/探测异常 → 现行为不变（不拦截）。
- **legacy 物理列探测**：mgmt public（managed_repos owner 域、SQL 归属地）在 `repo_bot_token_from_legacy_column_any` 里探测该列是否物理存在（`table_columns` 缓存 per process）；缺列 → 一次性 WARNING + 直接返回空串（不发 SQL）。该入口已按列名白名单收口，gitcode/github 列存在时行为不变。
- 既有 `(repo, field)` 每小时 WARNING 限频与 counter 观测不动。

### S3 db_setup 启动自检 `_check_schema_contracts()`

- 契约表（代码期望列 ↔ 期望迁移版本 ↔ 修复命令）：
  - `grape_t_plugin_registry`：`scope`、`owner_id` ← 迁移 `202612040006`，进程主库（plugin_state 读路径即 session_manager db）；
  - `grape_t_repo_credentials`：关系（基表或跨域视图）+ `id/repo_key/cred_type/value` ← 盖章版本 `202611220001`，insight 域路由（token_resolver rc 读路径同一路由）。
- 每契约一条 ERROR（含库名/表/列/期望版本/remediation：迁移 + `domain_view_freshness.py --repair`）；探测本身异常只 WARN（不伪装成缺列，与 #3897 口径一致）。
- `GRAPE_SCHEMA_SELFCHECK_STRICT=1` 时缺契约 → 抛错 fail-fast；默认只 ERROR 不阻断。
- 接线：`init_database()` 迁移完成 + `_ensure_platform_storage_columns` 之后、`_check_identity_relations()` 旁调用一次（进程内本就单次）。
- 测试用注入 probe（沿用 `_check_identity_relations(relation_kind=...)` 的 seam 模式）。

### S4 视图同步与配置

- `scripts/sync_domain_views.py`：`DEFAULT_SYNC_TABLES` 增 `grape_t_plugin_registry`；新增 per-table owner 解析——`owner_db_for(table, default_owner_db)`：从 `configs/table_ownership.json`（`src.kernel.table_ownership.owner_map()`）取归属域，按默认 owner 库名的 dev/prod 族推导该域库名（`grape_dev_mgmt` / `grape_mgmt_db` 族）。rc 的 owner 由此从 runtime 修正为 insight，与 `table_ownership.json` 归属唯一权威对齐。
- `scripts/view_create_missing_allowlist.txt`：登记 `grape_t_plugin_registry`（`grape_t_repo_credentials` 已在册）→ `--repair` 自动补建非 owner 库视图。
- `configs/table_ownership.json`：views 段 `grape_t_repo_credentials` 修正为 `["mgmt", "runtime"]`（owner=insight 的跨域视图应在 mgmt/runtime，原 `["insight","mgmt"]` 把 owner 库登记成了视图持有方，与归属不一致）。
- 部署顺序已由 `deploy/README.md` / `deploy-after-migrate.sh` 固化（迁移 → freshness --repair → 重启），README 补一行把两张表点名。

### S5 测试

- `tests/mgmt/test_issue_6605_plugin_state_schema_guard.py`：缺列（fake probe）→ disabled/hidden=None、registry=[]、零 SQL、ERROR 恰一条、重复调用不刷；列在位 → 行为零变化。
- `tests/kernel/test_issue_6605_repo_bot_schema_guard.py`：rc probe missing → 跳过 rc SQL、source=rc_schema_missing 不入缓存、ERROR 一条；legacy 列缺失 → 不发 SQL 返回空；probe 异常/端口未绑定 → 现行为。
- `tests/api/test_issue_6605_schema_contracts.py`（或并入 mgmt）：缺列 → ERROR + missing 列表；strict → 抛错；probe 注入。
- `tests/scripts/test_issue_6605_sync_owner.py`：`owner_db_for` 族推导 + allowlist 含 plugin_registry。

## 风险与对策（摘自原 Spec）

- 视图重建重置 DEFINER → 修复命令沿用 `--definer` 建议（README 已有）；
- 自检误报：探测异常只 WARN 不判缺列；strict 只在显式 opt-in；
- 告警去重掩盖新增受影响面：保留既有 counter/审计（不动 #3740 口径）。

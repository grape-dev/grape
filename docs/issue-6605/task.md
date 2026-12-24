# Task 拆解 — Issue #6605

按 TDD 红/绿分提交（每竖切片一测试一提交）：

| # | 切片 | 文件 | 测试 seam |
|---|------|------|-----------|
| 1 | plugin_state 缺列守卫 + 一次性告警 + registry-only 降噪 | `src/domains/runtime/engine/plugin_state.py` | `get_installed_plugins` / `collect_plugin_capabilities` 公开行为 |
| 2 | insight public `repo_credential_schema_ready` + tokens 端口候选 | `src/domains/insight/public/__init__.py`、`src/api/contracts_wiring.py` | 直接函数级（fake cursor） |
| 3 | token_resolver rc 探测 + legacy 物理列门（mgmt public 探测） | `src/kernel/token_resolver.py`、`src/domains/mgmt/public/__init__.py` | `RepoBotToken._fetch` 公开行为（source/不发 SQL） |
| 4 | db_setup `_check_schema_contracts` + strict | `src/api/db_setup.py` | 注入 probe 的函数级 |
| 5 | sync_domain_views per-table owner + allowlist + table_ownership 修正 + README | `scripts/sync_domain_views.py`、`scripts/view_create_missing_allowlist.txt`、`configs/table_ownership.json`、`deploy/README.md` | `owner_db_for` 纯函数 + allowlist 内容 |
| 6 | 全量回归 + 自审查 + pre-pr-check + 建 PR | — | — |

明确不做：rc 回填执行（SRE 流程）、删 legacy 分支、#6240/#3740 的展示与缓存。

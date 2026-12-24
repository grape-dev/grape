# Issue #7868 — 实现方案

## 在途 PR 差异核对（2026-12-24）
- PR #4512（#7799，base weekly-mys，open）：PR 订阅卡片物化汇总、dirty/代际失效、分页窗口合并与单飞；覆盖「大列全量聚合」中的 PR 订阅全仓扫描与「全量逃生口」的主要回退。本单不重复实现物化表/迁移，只补 dev 列表链其余遗漏。
- PR #4523（#7811，base dev，open）：需求中心 `/board` 单请求、前端 6 路并发收敛、读路径迁 `runtime_read` 与 MySQL 只读连接池；覆盖「前端并发/锁内读」方向。本单避免改 db_read 池实现与 board，只补齐 dev 列表链剩余读锁点。
- PR #4546（#7840，base weekly-mys，open）：detail/pipeline 的 `summary/fields` 投影；属响应体量方向，不在列表链范围。
- 额外发现 PR #4506（#7789，base weekly-mys，open）：列表分页收窄、light PR 查询、`fields=basic`；本单避免实现同款 PR light 查询与附件页收窄，只做不冲突的列表事件轻量聚合与串行查询消除。

## 改动点
1. `routes/issues.py`
   - `_list_events_by_issue(repo_keys, numbers)`：轻量列查询 + `IssueEventGroups(read_failed)`，列表路由替换 `_group_events_by_issue`。
   - `_repo_live_keys(repo_keys)`：一次 `SELECT DISTINCT repo_key ... WHERE repo_key IN (...)` 走 `runtime_read`，失败回退候选集。
   - `_issue_status_by_ids`：分块 IN 查询改 `runtime_read`，写代在查询后读取。
   - `list/upload/delete_issue_attachment` 的 issue 行读取迁 `runtime_read`；上传/删除成功清 `_ATTACH_CACHE`；PR disposition 写成功清 `_PR_SUB_CACHE`。
   - `_issue_stage_map`：`issue` 表成功且覆盖全部 `numbers` 时跳过 `issue_state` 兜底。
2. `issues_center.py`
   - `_get_issue_title` 迁 `runtime_read`。
   - `_query_tasks` 主 SELECT 追加 `stage, scene_id`；行形态满足时直接构建 stage map，旧形态回退 `_batch_fetch_issue_state`。
3. `schema_probe.py`
   - `column_exists` 同键并发冷 miss 用 Event 单飞；探测失败不缓存且释放等待者；`invalidate_schema_cache` 同时清 `_COLUMN_INFLIGHT`。
4. 基线收紧：`configs/read_path_lock_baseline.json` 重新生成（246 → 242）。

## 测试
- 新增 `tests/runtime/test_issue_7868_issues_list_chain.py`：轻量事件列/空集合零 SQL/读失败标记、stage 兜底跳过与回退、repo live keys 单查无锁、状态回读无锁、schema probe 并发单飞与失效重探。
- 回归执行：`python3 -m pytest -q tests/runtime/test_issue_7868_issues_list_chain.py`、相关既有列表/缓存/门禁测试、`make test-domains`。

## 风险与约束
- 不改响应字段/筛选/分页/可见性；显式全量逃生口语义保留。
- 24h faro 复测依赖生产部署与监控数据，编码环境无法采样，如实记录为待部署复测项。

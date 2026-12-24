# Issue #7868 — /api/issues 列表链四类根因治理

## 目标
治理 `GET /api/issues/{owner}/{repo}` 列表链四类根因，压降 p95 与累计等待；沿用母单 #7864 faro 口径基线（24h：54,050 次调用、p50 1.4s、p95 28.2s、>3s 35.0%、累计等待 652,207s）。不改变响应字段、筛选、分页与可见性语义。

## 四类根因与定位

### 1. 大列全量聚合
- 列表路由原先复用 `/events`/详情共用的 `_group_events_by_issue()`：对返回页全部 issue 的事件读取 `result`、`failure_info` 并逐条执行 `parse_failure_info`/`terminal_fields`/`cascade.fetch_display_meta`，而列表只消费 `events_count` 与 `latest_event{seq,status,title,created_at}`。
- `_query_tasks()` 主查询已含 issue 行，却再调 `_batch_fetch_issue_state()` 重查 `stage/scene_id`。
- PR 订阅伪卡片全仓事件读取 `result/payload` 由在途 PR #4512（#7799）物化汇总治理；详情/管线响应体量由 #4546（#7840）治理，不在列表链范围。

### 2. 串行 SQL ×10+
- 列表请求内：repo_key 候选存在性逐 key 查询、`_count_issues`、`_query_tasks` 主查询 + 4 个批量补查 + 场景解析、PR 订阅事件/审核点/处置票据/任务状态 4~6 条串行 SQL、`_issue_stage_map` 2 条、附件批次、场景选项。
- `_issue_stage_map()` 即使 `issue` 表已覆盖全部请求编号，仍固定执行 `issue_state` 兜底查询。
- 前端需求中心 6 路并发由在途 PR #4523（#7811）合并为 `/board` 单请求；列表分页收窄与 light PR 查询由在途 PR #4506（#7789）覆盖，本单只补当前 dev 基线的遗漏项。

### 3. 锁内读
- `list_repo_issues()` 对每个 repo_key 在进程级 `db_lock` 内执行 `SELECT 1 FROM issue ...`。
- `_issue_status_by_ids()` 列表缓存新鲜度回读在 `db_lock` 内执行；`_get_issue_title()` 读事件/issue 标题在 `db_lock` 内；附件上传/列表/删除的 issue 行读取在 `db_lock` 内。
- 在途 PR #4523（#7811）覆盖 board/列表读路径迁 `runtime_read` 与 MySQL 只读池；本单补齐 dev 基线剩余纯读锁。

### 4. 全量逃生口
- 列表默认分页路径与显式 `per_page=0`/`recent_terminal=0` 全量路径并存；显式全量按契约保留。
- `_query_pr_subscription_events(cache=True)` 缓存 miss 时回落到整仓 `issue_id LIKE '#pr_%'` 扫描；在途 PR #4512（#7799）以物化汇总 + dirty/代际失效治理。
- 列表事件聚合在编号集合为空（当前页无 issue）时曾可能退化为整仓扫描；现明确零 SQL 短路。
- 缓存失效触发点缺失：PR 失败处置写入未清 `_PR_SUB_CACHE`，附件上传/删除未清 `_ATTACH_CACHE`；schema 探测并发冷 miss 无单飞。

## 本单改动
- 新增 `_list_events_by_issue()`：列表专用事件聚合仅取 `seq/issue_id/event_type/title/status/created_at/entity_type/repo_key`，不读 `result/payload/failure_info`，不解析终端/级联；空编号零 SQL；读失败保留 `read_failed` 标记；与 `_group_events_by_issue()` 共享查询构造与分组 helper，仅列投影/行映射不同。
- 新增 `_repo_live_keys()`：repo_key 存在性合并为一次 `runtime_read` 查询（无 `db_lock`）。
- `_issue_status_by_ids()` / `_get_issue_title()` / 附件顶点 issue 行读取迁 `runtime_read`；状态快照仅在读前/读后写代一致时写入，不一致作废窗口，保持写后即读。
- `_query_tasks()` 主查询补 `stage/scene_id` 列（兼容旧行形态），消除第二次 issue 查询；`_issue_stage_map()` 在 `issue` 表已覆盖全部编号时跳过 `issue_state` 兜底。
- PR 处置写入清 `_PR_SUB_CACHE`；附件上传/删除清 `_ATTACH_CACHE`。
- `schema_probe.column_exists()` 同键并发冷 miss 单飞，仅探测一次；探测失败/失效后等待者循环 claim 重新登记，失效先唤醒等待者再清 in-flight 表。
- 静态门禁 `configs/read_path_lock_baseline.json` 收紧（246 → 242）。

## 验收口径
- 四类根因定位与措施可追溯（本文件 + PR 描述）；在途 PR 差异已核对：已覆盖项不重复实现，只补 dev 基线差异。
- 回归：`make test-domains` + `tests/runtime/test_issue_7868_issues_list_chain.py`。
- faro 24h 同口径复测：编码环境无法访问生产 faro 数据，未伪造 24h 结果；部署后按 #7864 同口径（faro.tracing.fetch、路由模板聚合、24h 窗口）复测 p95/累计等待，核心接口 p95 ≤ 1s 目标以生产复测为准，阶段目标先记录压降幅度与约束。

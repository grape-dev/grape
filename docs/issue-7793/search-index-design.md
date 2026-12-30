# Issue #7793 Search Index Design

## 背景与目标
修复仓库浏览页按关键字（如 `issuer`）检索 Issue / 事件时无服务端超时与取数上限、
且检索列走无索引 `%kw%` LIKE 扫描导致查询挂起的问题。

## 范围
- `src/domains/runtime/routes/issues.py`：`issues_list` / `issues_mine` 的 `q` 搜索走
  索引（SQLite FTS5 trigram / MySQL ngram FULLTEXT），短关键词回退 LIKE，受超时与结果上限约束。
- `src/domains/runtime/public/__init__.py`：`events_search`、`event_seq_page`、
  `events_search_global`、`agent_types_search_global` 增加服务端超时（raise
  `SearchTimeoutError`，错误码 `search_timeout`）与结果上限。
- `src/domains/insight/routes/search.py`：`/api/search` 透传搜索超时错误码
  （HTTP 504 `search_timeout`）并对事件/仓库/智能体结果统一施加结果上限。
- `src/domains/runtime/routes/internal.py` 与 `src/domains/mgmt/routes/agents.py`：
  runtime 内部事件搜索路由把超时映射为 504，mgmt Agent 事件历史路径不再吞掉超时。
- 新增迁移 `202612230009`：SQLite FTS5 虚拟表+触发器 / MySQL FULLTEXT 索引，
  以及 `events(repo_key, agent_type, seq)` 复合索引。

## 设计
1. 索引层：迁移 `202612230009`（`src/domains/runtime/migrations/search_fts_indexes.py`）
   - SQLite：`grape_t_issue_search_fts`（title, issue_number）与 `grape_t_events_search_fts`
     （seq, title, summary, event_type, repo_key, issue_id, actor）FTS5 trigram 外部内容表，
     AFTER INSERT/DELETE/UPDATE 触发器以显式 `rowid = events.seq` 同步，首次建表执行 `rebuild`。
   - MySQL：`ft_issue_search`（title, issue_number）、`ft_events_search`
     （issue_id, event_type, title, summary, actor）、`ft_events_global`
     （title, event_type, repo_key）FULLTEXT 索引，统一要求 `ngram` parser；
     parser 不可用时迁移显式失败而不是静默回退默认分词器。
     `events.seq` 为数值列，不能进入 MySQL FULLTEXT 索引，数值关键词路径用 LIKE 保留 seq 命中。
   - 幂等判存；post_check 缺对象即 raise（不盖章、下次启动重试）。
2. 查询层：
   - `issues_list` / `issues_mine` q 长度 >=3 走索引，否则回退 LIKE；
     分页/全量结果按 `SEARCH_MAX_RESULTS` 截断。
   - `events_search` / `event_seq_page` 命中字段保持
     `seq/issue_id/event_type/title/summary/actor`：SQLite 用 FTS5 列过滤
     `{seq issue_id event_type title summary actor}`，不匹配 `repo_key`；
     MySQL 用同列 FULLTEXT `BOOLEAN MODE` 短语匹配并叠加精确 LIKE 校验。
   - `events_search_global` 保持原命中字段 `title/event_type/repo_key` 与 10 行候选窗口
     （可被 `SEARCH_MAX_RESULTS` 压低）。
   - 共享谓词构造集中在 `src/domains/runtime/search_sql.py`，避免路由与 public 重复。
3. 超时层：`src/domains/runtime/search_policy.py`
   - `SEARCH_TIMEOUT_SECONDS` 默认 5s；SQLite 通过 `set_progress_handler` 到期中断，
     MySQL 通过会话 `max_execution_time` 中断并还原；`run_search` 返回前复核 deadline。
   - 统一 `SearchTimeoutError`（code=`search_timeout`）；`/api/search`、`issues_list`、
     `issues_mine`、runtime 内部事件路由与 mgmt Agent 事件历史均映射为 504，
     `_query_tasks` / `_count_issues` 不再吞掉超时异常。
4. 语义说明（MySQL）：
   - SQLite trigram 与 MySQL ngram 的分词/停用词能力不同；MySQL 采用
     `BOOLEAN MODE` 短语匹配并叠加精确 LIKE，保证返回行满足原子串语义。
   - ngram 分词/停用词仍决定候选集：极少数全部 ngram 落入默认停用词的关键词在
     MySQL 侧可能漏召回，此时需回退 LIKE。
   - 短关键词（<3 字符）、非字母数字关键词（空格/标点/`#` 等）以及 events 数值关键词
     回退 LIKE，保持原 `%kw%` LIKE 的结果口径；这些关键词不享受全文索引加速。
   - MySQL FULLTEXT 索引仅能包含字符串列，因此 events 命中字段中的 `seq` 走
     LIKE 回退路径，其余五个文本列由 `ft_events_search` 覆盖。

## 验收与回归
- `SEARCH_TIMEOUT_SECONDS`、`SEARCH_MAX_RESULTS` 可配置且生效；
- EXPLAIN 显示检索命中 FTS/索引，不再对 `issue` 做全表 `%kw%` 扫描；
- 超时返回 504 `search_timeout`（含 DB 中断穿透 `_query_tasks`/`_count_issues` 与路由映射）；
- 回归测试：`tests/runtime/test_issue_7793_search_fts_timeout.py` 覆盖触发器 rowid
  UPDATE/删除重插、命中字段、结果上限、真实 DB interrupt、/api/search 与内部路由透传、
  路由生成 SQL 的 EXPLAIN；`tests/runtime/test_issue_7793_mysql_search.py` 在提供
  `GRAPE_TEST_MYSQL_SOCKET` 时执行 MySQL ngram 短语/LIKE 语义验证（否则跳过）。

## 性能证据（本地 SQLite，合成数据）
数据量：50,000 issues / 100,000 events（repo `gitcode:grape-dev/grape`，关键词 `issuer`）。
- issues：LIKE 全表扫描 21.66 ms（1352 行） vs FTS 3.29 ms（1352 行）；
  EXPLAIN：LIKE 为 `SCAN issue`，FTS 为 `SCAN grape_t_issue_search_fts VIRTUAL TABLE` +
  `SEARCH issue USING INTEGER PRIMARY KEY (rowid=?)`。
- events：LIKE 61.14 ms（1099 行） vs FTS 4.16 ms（1099 行）；
  EXPLAIN：`SEARCH events USING COVERING INDEX idx_events_repo_agent_seq` +
  `SCAN grape_t_events_search_fts VIRTUAL TABLE`。

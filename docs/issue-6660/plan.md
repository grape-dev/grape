# Plan — Issue #6660（B/C 代码侧）

## 现状（代码线索）

- `src/kernel/session_manager.py:686 create_conversation`：general 会话命中 1062 直接抛
  `ConversationDuplicateUnresolved`（`#5444` 语义：general 不得复用旧窗口）。
- `src/domains/runtime/routes/chat.py:288 new_conversation`：不捕获该异常 → FastAPI 裸 500。
- `scripts/migrations/010_chat_conv_partial_unique_mysql.py`：手工脚本，具备
  `--dry-run/--apply/--rollback`，但仓库内没有自动 runner，也没有任何启动期核对。
- 既有可观测设施：`src/kernel/*_metrics.py` 定义「可安装收集器」，由
  `src/domains/insight/observability/__init__.py` 的 `install(registry)` 注册进 `/metrics`；
  `src/domains/runtime/engine/bot_token_health.py` 是「锁单飞 + 周期循环 + start() 幂等」
  的现成形态；`src/api/server_tasks.py:start_event_tasks` 是 Event 进程周期任务的接线点。

## 方案

### B：索引形态健康检查（`src/domains/runtime/migrations/chat_conv_index_health.py`）

- `classify_index_state(index_columns, has_dedupe_column)`：纯函数，把 information_schema
  读到的索引列序 + 生成列存在性判成 `ok` / `legacy_full_unique` / `index_missing` /
  `index_shape_mismatch` / `dedupe_column_missing`。判据与迁移 010 的 `inspect()` 同口径：
  索引列序必须恰为 `[conv_dedupe_key]` 且生成列存在。
- `inspect_chat_conv_index(conn=None)`：MySQL 走 `information_schema`（表 `chat_conversations`、
  索引 `idx_chat_conv_repo_issue`）；SQLite/不可判 → `state=skipped`（部分索引本就正确）。
- `check_chat_conv_index_health()`：检查 + 不健康时一条 ERROR 日志（含状态、索引列序、
  修复命令）与指标自增；**不抛异常**（启动期自检不得阻断启动），返回报告字典。
- 周期巡检：`start_chat_conv_index_health()` 幂等启动协程，间隔
  `GRAPE_CHAT_CONV_INDEX_CHECK_SECONDS`（默认 3600，最小 60），`acquire_lock` 单飞；
  首轮立即检查。接线点 = `start_event_tasks`（Event 进程，runtime 库 owner），
  与 `bot_token_health` 同组。

### 指标（`src/kernel/chat_conv_index_metrics.py`，kernel 不 import domains）

- `grape_chat_conv_index_healthy`（Gauge 0/1）
- `grape_chat_conv_index_unhealthy_total{reason}`（Counter）
- `grape_chat_conv_duplicate_total{conv_type,outcome}`（Counter，C 用；`recovered|unresolved`）
- 未 install 时全部 observe 为 no-op；在 `observability/__init__.py` 注册。

### C：general 撞键可观测 + 幂等恢复（`src/kernel/session_manager.py`）

- 1062 分支按 `conv_type` 分流：general（非 issue 绑定）→ 记一次结构化事件 + 指标，
  用**新 cid 重试 1 次**；重试成功即返回新 id（幂等：不产生重复会话，也不复用旧窗口）；
  仍 1062 → 抛 `ConversationDuplicateUnresolved`（已带 `user_id/repo_key/issue_number/conv_type`）
  并把 `retryable`/`code` 显式挂在异常上，供路由映射。
- task 分支保持 `#4183/#5444` 原语义（业务键 get-or-create 兜底，不重试）。

### 路由（`src/domains/runtime/routes/chat.py:new_conversation`）

- 捕获 `ConversationDuplicateUnresolved` → `HTTPException(503, {"code": 503,
  "error": "conversation_create_conflict", "message": "新建对话失败，请稍后重试",
  "retryable": true})`：结构化可恢复错误，不再裸 500 与 traceback 刷屏。

## 测试 seam

- 健康检查：`classify_index_state` 是纯函数 seam（旧全列唯一 / 生成列唯一 / 缺失 /
  列缺失四形态），不依赖 MySQL 即可锁定判据。
- 撞键恢复：沿用 `tests/runtime/test_issue_5444_general_conversation_new_id.py` 的
  `conversation_insert` 注入 seam，覆盖「首次撞键→新 cid 重试成功」与
  「两次均撞键→结构化可恢复错误」两端。

## 不做

- 不自动执行迁移 010（生产 DDL 属独立变更窗口，A 项）。
- 不改 `#5444` 已定的 task 会话 get-or-create 防重语义。
- 不引入通用迁移 runner 框架。
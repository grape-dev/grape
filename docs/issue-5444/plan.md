# Issue #5444 方案设计

## 1. MySQL 端部分唯一索引等价实现
`src/kernel/mysql_compat.py` 的 `CREATE [UNIQUE] INDEX IF NOT EXISTS` 特判：

- 识别 UNIQUE + WHERE：
  - `idx_chat_conv_repo_issue` → 在 `chat_conversations` 上确保生成列
    `conv_dedupe_key`（`CASE WHEN issue_number > 0 AND repo_key <> '' AND conv_type = 'task'
    THEN CONCAT(user_id, '|', repo_key, '|', issue_number) ELSE NULL END`），
    并在该列上建同名唯一索引。general 行生成 NULL，MySQL 唯一索引允许多 NULL。
  - 其它部分唯一索引 → 跳过创建并 WARNING，绝不放大成全列唯一索引。
- 非唯一索引的 WHERE 仍可丢弃（只少过滤，不会误约束）。
- 列/索引均按 `information_schema` 判存在；并发启动的 1060/1061 幂等放行。
- 存量旧全列唯一索引不在启动期贸然 DROP，提示由迁移 010 收敛。

新装库：`db_setup._create_indexes()` 的 DDL 不变，经兼容层执行时自动生成列 + 生成列唯一索引，不再产生全列唯一索引。

## 2. 存量迁移/回滚
新增 `scripts/migrations/010_chat_conv_partial_unique_mysql.py`：
- 仅 MySQL；`--dry-run`（默认）/`--apply`/`--rollback`。
- 迁移：预检任务业务键重复 → 补生成列 → DROP 旧全列唯一索引 → 建生成列唯一索引。
- 回滚：先检测 4 列全列键重复，存在合法多 general 行时拒绝；否则删生成列索引/列并恢复全列唯一索引。
- `GET_LOCK` 串行化多实例执行；重复执行幂等。

## 3. create_conversation 语义
`src/kernel/session_manager.py`：
- `_is_task_conv = conv_type == 'task' and int(issue_number) > 0`。
- 首次 INSERT 返回新 id。
- 命中 1062：仅任务会话按业务键 get-or-create 复用；general 或 issue_number<=0 抛 `ConversationDuplicateUnresolved`，不静默复用。

## 4. 前端
`ChatView.vue` 新建/切换/刷新逻辑本身已正确（使用后端新 id、按 conv_id 拉历史、lastConv 不存在回退首项）。本次以源码级测试锁定，避免后端修复后前端回归。

## 测试
- `tests/kernel/test_issue_5444_partial_unique_mysql.py`：DDL 翻译。
- `tests/runtime/test_issue_5444_general_conversation_new_id.py`：general 新 id / task 复用 / 1062 语义。
- `tests/api/test_issue_5444_chat_conv_partial_unique_migration.py`：迁移幂等与回滚前置。
- `tests/api/test_issue_5444_chat_conv_partial_unique_mysql_gate.py`：MySQL 真库门禁（`GRAPE_GATE_TEST=1`）。
- `tests/js/test_issue_5444_chat_new_conversation.js`：前端映射回归。
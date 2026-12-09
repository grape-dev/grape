# Issue #5444 任务拆解

- [x] `src/kernel/mysql_compat.py`：部分 UNIQUE 索引不再降级；chat 索引用生成列等价实现；其它跳过 + WARNING。
- [x] `src/kernel/session_manager.py`：general 恒新建；1062 兜底仅 `conv_type='task' and issue_number>0`。
- [x] `scripts/migrations/010_chat_conv_partial_unique_mysql.py`：存量迁移/回滚，幂等，回滚前置检测。
- [x] 测试：
  - [x] kernel：DDL 翻译（生成列唯一索引 / 其它跳过 / 非唯一保留）。
  - [x] runtime：两条 general 不同 id、task 复用、general 1062 显式失败。
  - [x] api：迁移幂等、任务重复预检、回滚重复前置、回滚恢复。
  - [x] MySQL 门禁（需 `GRAPE_GATE_TEST=1`）。
  - [x] js：前端新建/切换/刷新映射源码级回归。
- [x] 文档：spec / plan / task。
- [ ] 回归：`make lint`、架构检查、相关 pytest 全绿。
- [ ] 建 PR → Issue 评论 → A2A QA。
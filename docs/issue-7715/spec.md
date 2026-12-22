# Issue #7715 需求文档（Spec 摘要）

目标：将运行域任务编排纯读路径从进程级 `db_lock` 迁出到 `runtime_read`；为 schema
探测补进程级缓存并按 DDL 版本/连接代次失效；为 QA/PR 账本查询补结构化索引列与迁移/回滚。

范围：
- `schema_probe.column_exists` 进程级缓存与失效触发点；
- QA/PR 账本查询走 `events.pr_number` 影子列 + `idx_events_repo_pr_seq`，LIKE 仅回退；
- 读路径迁移 `runtime_read`：QA 账本查询、事件详情/列表读、issues/events 路由读；
- 棘轮门禁 `scripts/check_read_path_lock.py` 纳入 `make lint`；
- 迁移脚本、回滚方案、explain 与并发读写回归。

不做：写路径/事务 `db_lock` 迁移、Step 1/1b/2 结构改动、Step 4/5/6/7 等。

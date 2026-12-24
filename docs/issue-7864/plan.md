# Plan: Issue #7864

## 分组与实现顺序

1. **基线固化**：将 Issue 评论中的 24h faro 指标写入 `slow-endpoints.md`，作为后续对比基准。
2. **读路径免锁**：跨域读统一走 `db_registry.read_cursor_for("runtime")`，runtime 域内读走 `runtime_read`，避免进程级 `db_lock` 串行所有请求。
3. **N+1/重复查询收敛**：
   - takeover：`skipped_dispatch_counts()` 两次批量查询替代 2N 次锁内查询，边界语义逐会话冻结。
   - with-pipeline：`count_scene_scopes()` 直接返回当前作用域 total 与配对作用域计数；`_attach_node_scope_checks` 支持跨场景共享判定缓存；skill_id 显示名按请求缓存。
   - branches：前两页顺序探测，后续页用 `ThreadPoolExecutor` 并发，按页序合并并保留串行停止/截断行为。
   - task status：`get_task_status_view()` 只取 8 列，不解密 `env_extra`、不 join `agent_runtimes`。
4. **事件详情**：`get_agent_logs(..., reader=...)` 支持只读免锁游标，event detail 传入 `runtime_read`。
5. **不重复改造**：issues/mine 列表主链由 #7868 承载；本单只改 issue pipeline detail 等无冲突读路径。

## 约束

- 不改接口响应字段与前端调用方式。
- 分支并发值 `_BRANCHES_FETCH_WORKERS = 5` 登记于 `pending-values.md`。
- 现有测试对单库/SQLite 拓扑的 `db`/`db_lock` monkeypatch 仍生效：`read_cursor_for` 在单库拓扑回落原路径，三库自有 DSN 才走独立只读连接。

## 验证

- `python3 -m py_compile` 受改模块。
- 新增 `tests/runtime/test_issue_7864_slow_endpoint_governance.py` 覆盖批量计数、免锁读取、窄列状态查询、场景计数语义、分支并发顺序/截断。
- 相关既有测试：takeover、pipeline、event log、scene pagination。
- 本地微基准对比分支串行/并发耗时，记录于 PR 描述。

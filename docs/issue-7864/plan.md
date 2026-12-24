# Plan: Issue #7864

## 分组与实现顺序

1. **基线固化**：将 Issue 评论中的 24h faro 指标写入 `slow-endpoints.md`，作为后续对比基准。
2. **读路径免锁**：跨域读统一走 `db_registry.read_cursor_for("runtime")`，runtime 域内读走 `runtime_read`，避免进程级 `db_lock` 串行所有请求。
3. **N+1/重复查询收敛**：
   - takeover：`skipped_dispatch_counts()` 两次批量查询替代 2N 次锁内查询，边界语义逐会话冻结。
   - with-pipeline：`count_scene_scopes()` 直接返回当前作用域 total 与配对作用域计数；`_attach_node_scope_checks` 支持跨场景共享判定缓存；skill_id 显示名按请求缓存。
   - branches：前两页顺序探测，后续页用 `ThreadPoolExecutor` 滚动窗口并发（每批最多 `_BRANCHES_FETCH_WORKERS` 页，仅当批内末页满页才提交下一批），按页序合并并保留短页/错误停止与截断语义。
   - task status：`get_task_status_view()` 只取 8 列，不解密 `env_extra`、不 join `agent_runtimes`。
4. **事件详情**：`get_agent_logs(..., reader=...)` 支持只读免锁游标，event detail 传入 `runtime_read`。
5. **不重复改造**：issues/mine 列表主链由 #7868 承载；本单只改 issue pipeline detail 等无冲突读路径。

## 约束

- 不改接口响应字段与前端调用方式。
- 分支并发值 `_BRANCHES_FETCH_WORKERS` 未取得五源来源，按 B2 占位法保持 env 可配置、默认 1（串行），登记于 `pending-values.md`（`INSUFFICIENT DATA TO VERIFY`）。
- 现有测试对单库/SQLite 拓扑的 `db`/`db_lock` monkeypatch 与 `pipeline._rt_db` 注入缝仍生效：默认 `_DomainDbProxy` 走只读免锁通道，`_rt_db` 被替换为测试夹具时回落 `with db_lock: db.cursor()`；`read_cursor_for` 在单库拓扑回落原路径，三库自有 DSN 才走独立只读连接。

## 验证

- `python3 -m py_compile` 受改模块。
- 新增 `tests/runtime/test_issue_7864_slow_endpoint_governance.py`（批量计数、免锁读取、窄列状态查询）与 `tests/mgmt/test_issue_7864_scene_governance.py`（场景计数语义、分支滚动窗口并发页序与短页停止）。
- 相关既有测试：takeover、pipeline、event log、scene pagination。
- 分支并发度默认 1（串行），W>1 的微基准在按 `pending-values.md` 实测收敛后记录于 PR 描述。

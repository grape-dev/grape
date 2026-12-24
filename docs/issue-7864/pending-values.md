# Pending Values: Issue #7864

`_BRANCHES_FETCH_WORKERS`（`src/domains/mgmt/routes/scenes.py`，env `BRANCHES_FETCH_WORKERS`）：

- 状态：`INSUFFICIENT DATA TO VERIFY`
- 占位：`<undecided: 需要 GitCode 分支接口限流阈值与 W=2/3/5 并发吞吐/p95/错误率实测>`
- 当前默认 1（保持原串行语义），未以经验值定最终并发度；五源（已有 rationale / 厂商文档 / 标准或 RFC / 本项目实测 / 明确业务要求）均未成立。
- 所需测量：GitCode 分支列表接口限流阈值（429/5xx 触发条件）、W=2/3/5 并发下 20 页拉取的吞吐与 p95、错误率；数据到位后收敛最终值并移除占位。

人工复核项（待业务/运维确认，不阻塞当前回归）：

- `skipped_dispatch_counts` 的 `(repo_key, issue_id)` OR 链查询：`takeover_sessions` 当前索引为 `active_key/task_id/status`，无 `(repo_key, issue_id)` 覆盖索引；路由 `limit` 无上限。需按真实数据 `EXPLAIN` 确认索引命中与 SQLite 表达式/参数上限，再决定是否改元组 IN/临时表分批或补索引。
- `_load_takeover_skip_sources` 两次只读查询共用同一 `except Exception`，任一失败整页计数归零：`CS3-02` 需业务确认该 best-effort 降级口径是否可接受，或缩小捕获范围。
- `/api/takeover/sessions` 列表过期清理 `UPDATE`+`commit` 仍走写锁（`src/domains/runtime/engine/takeover.py`）：需评估是否仅在存在过期会话时清理或节流。
- `/api/runtime/tasks/{task_id}/status` 前置鉴权 `_load_task_read_anchors` 仍 `LEFT JOIN agent_runtimes`（`src/domains/runtime/task_access.py`）：需评估是否窄化锚点查询。
- 分支并发度与 24h faro 同口径复测：按上述并发实测数据收敛后记录收益。
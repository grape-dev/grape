# Plan: Issue #6723

## 归属校验改域游标（routes/runtime.py）
- `_require_runtime_owned()`：`with db_lock: c = db.cursor()` → `with _domain_cursor("runtime") as c:`；SQL/403 语义不变。域游标在单库拓扑回落分支自带 `db_lock`，三库拓扑走 runtime 域连接，锁序与同文件其它 runtime 域查询一致，不再混持 `db_lock`。
- `_require_runtime_owned_uid()`：同上改法，返回值（runtime_id）语义不变。

## lookup_task_by_event_seq（engine/service.py，#6375 补齐）
- 位置：`claim` 附近；读连接 `_rt_db.cursor()`（`_DomainDbProxy` 三库拓扑自动路由 runtime 域），包 `db_lock`（与 `claim`/`chat_target_claimable_reason` 同口径）。
- SQL（纯 SELECT，候选骨架与 claim 的 `_pool_match_sql` 一致）：

```sql
SELECT id, issue_id, event_seq, agent_type, created_at
FROM agent_tasks
WHERE event_seq=? AND status='queued'
  AND (runtime_id=? OR (runtime_id=0 AND pool_agent_type!=''))
ORDER BY created_at ASC, id ASC LIMIT 1
```

- 命中 → `{"task_id","issue_id","event_seq","agent_type","created_at"}`（路由 docstring 契约）；未命中 → None（路由层转 `{"task": null}`）。已被领走（status 变化）自然未命中 = 许可已消费。

## 测试
- 红：`tests/runtime/test_issue_520_bound_claim.py` case7 现挂 AttributeError（红测试已存在，不新增用例）。
- 绿：修后 case7/8/9/10/12 全绿。

## 改动点
1. `src/domains/runtime/routes/runtime.py`：两个归属校验函数。
2. `src/domains/runtime/engine/service.py`：新增 `lookup_task_by_event_seq`。

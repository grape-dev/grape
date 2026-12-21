# Issue #7247 方案：派发失败响应保留事件引用

## 实现路径
1. `src/api/a2a_dispatch.py`：auto-select 无引擎/异常分支在 `_fail_event(seq)` 后返回
   `status=failed`、`seq=seq`，不再退化为 `ok/seq=0`。
2. `src/domains/runtime/event_store.py`：新增 `read_event_failure(repo_key, seq)`，只读回
   `status/result/failed_node/failure_info`；老库无 `failure_info`/`failed_node` 列时降级。
3. `src/domains/runtime/routes/webhook.py`：`_augment_a2a_dispatch_response` 对 failed+seq>0
   响应补 `event_seq/failure_info/suggested_command/failed_node/event` 与
   `dispatch_outcome=dispatched_failed`；failed+seq=0 标 `not_dispatched`。端点异常兜底保留
   已创建事件的 seq，并走同一响应增强。
4. `contracts/a2a_handoff_response.schema.json`：新增 `event_seq`、`failure_info`、
   `dispatch_outcome` 字段说明。

## 兼容性
只新增字段，既有 `status=ok/failed`、`handoff_result`、`seq` 语义不变；`failure_info`
原样透出，不写凭据与堆栈。

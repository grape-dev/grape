# Plan: Issue #6586

## 设计要点
- 以 `queue_explicit` 区分「未声明 queue」与显式 `queue=false`：前者与 `queue=true` 共用 `_requeue_on_engine_unreachable`，后者保留 #5418 即时失败。
- 同步路径（`run_a2a_dispatch` 预检/无引擎/场景离线/本机引擎空集）与异步 listener 共用同一判定；排队 drain 传 `from_queue_drain=True`，由 drain 自行续投/退避/TTL。
- 聚合重排事件（payload.aggregate_recheck）优先走原有退避/降级，不被引擎排队覆盖。
- 失败诊断：`_dispatch_fail_diag` 统一 code/phase/target_stage/target_node/ref_seq/retryable/suggested_action；`_record_dispatch_not_confirmed` 与 `_fail_event` 补齐缺省字段并写入 `failure_info`。
- 读取侧：失败事件无 agent_task 时，pipeline 段以事件 `result`/`failure_info` 生成 `result_ref` 摘要，并在空 logs 时补派发侧失败摘要。

## 验证
- `pytest tests/runtime/test_issue_6586_a2a_direct_dispatch_failure.py`
- 关联回归：5418 / 3790 / 476 / 6003 / 6407 / 329
- `make lint`、`python3 scripts/check-arch.py`

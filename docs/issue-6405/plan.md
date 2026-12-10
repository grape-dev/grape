# Plan: Issue #6405

## 方案
1. 新增 `src/domains/runtime/engine/result_validity.py` 作为收尾结果有效性判定单一来源。
   - 相关性：结构化收尾块优先；JSON 文档需引用本单编号/PR/分支，否则 blocked；
     纯文本结论保守放行，避免误杀正常样本。
   - 结构校验：`validate_structured_output_schema` 校验 actions/conclusion 等字段类型。
   - 降级映射：failed→failed/result_invalid，blocked→blocked/result_blocked，
     empty_delivery→failed/empty_delivery。
2. `service.complete_task` 在成功上报（已过交付核实/账号安全闸门）后调用判定；
   不通过则 `exit_code=1`、按 outcome 落任务终态、写结构化 errors 与 failure_category、
   事件 result 前置原因码；结构化输出复活路径不覆盖该降级。
3. `update_task_status` 支持可选 `failure_category` 小字段写入（不传则不改写）。
4. `context_compaction` 增加 token 预算（默认 65536）触发与超预算收缩保留窗口。
5. `health_scorer` 新增 `zero_delivery_tasks` 独立计数：快照 query 统计
   failure_category ∈ {empty_delivery,result_invalid,result_blocked}，落
   `runtime_health_scores.zero_delivery_tasks`，不改写 total/failed/health_score。

## Affected Files
- 新增 `src/domains/runtime/engine/result_validity.py`
- 修改 `src/domains/runtime/engine/service.py`
- 修改 `src/domains/runtime/engine/context_compaction.py`
- 修改 `src/domains/runtime/engine/health_scorer.py`
- 修改 `src/domains/runtime/migrations_ddl.py`、`src/api/db_setup.py`
- 新增 `tests/runtime/test_issue_6405_result_validity.py`
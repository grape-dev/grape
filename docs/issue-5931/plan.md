# Plan: Issue #5931

## 修改点

| 文件 | 改动 |
|------|------|
| `src/api/a2a_dispatch.py` | `apply_a2a_sha_authority` 的 `setdefault` 改覆盖，并写 `GRAPE_REVIEW_HEAD_SHA_SOURCE` |
| `src/domains/runtime/pipeline/event_pipeline.py` | `_inject_issue_pr_env` 增加 `agent_type` 参数；已有权威值优先；inspector 实时解析 head；失败降级标注 |
| `src/domains/runtime/engine/direct_executor.py` | 调用 `_inject_issue_pr_env` 时传 `agent_type` |
| `src/kernel/prompt_builder.py` | QA prompt 说明 env 来源及「payload 来源可能滞后，以 pulls get 为准」 |

## 取值优先级（单一事实源）

1. `env_extra["GRAPE_REVIEW_HEAD_SHA"]` 已有的权威值（来自 `apply_a2a_sha_authority`）；
2. inspector（qa）带 PR 号时 `pulls.get:head.sha` 实时值；
3. 事件 payload 的 head sha（初值；权威解析失败时保留并标注 degraded）。

`GRAPE_REVIEW_HEAD_REF` 与 sha 同源更新；`GRAPE_DELIVERY_SHA` 由 repogit 建树对齐
结果装配，输入 `delivery_sha` 即上述权威 env，direct/worker 两入口同源。

## 测试

`tests/runtime/test_issue_5931_pr_update_env_refresh.py`：

- 权威 delivery_sha 覆盖 `_env_extra` 旧 head；
- 注入侧优先保留权威值，不再回写 payload；
- inspector 以 pulls.get 实时 head 为准；
- 非 inspector 保持 payload 行为；
- 解析失败降级保留旧值且标注；
- `GRAPE_DELIVERY_SHA` 与 `GRAPE_REVIEW_HEAD_SHA` 同源（含 direct/worker 源级审计）。
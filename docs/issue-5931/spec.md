# Spec: Issue #5931 — pull_request_updated 事件 env 刷新 GRAPE_REVIEW_HEAD_SHA/GRAPE_DELIVERY_SHA

## 目标

`pull_request_updated` 及 A2A 派发生成的 QA 任务 env 中，`GRAPE_REVIEW_HEAD_SHA` /
`GRAPE_DELIVERY_SHA` 指向该 PR 当前 `head.sha`；权威值不可用时保留事件 payload 初值并
显式标注 `GRAPE_REVIEW_HEAD_SHA_SOURCE`，不再静默停在上一轮旧 head。

## 根因

1. `src/api/a2a_dispatch.py::apply_a2a_sha_authority` 已通过 `pulls.get` 解析权威
   `delivery_sha`，但写 `evt["_env_extra"]` 时用 `setdefault`——旧值已存在则永不覆盖。
2. `src/domains/runtime/pipeline/event_pipeline.py::_inject_issue_pr_env` 在
   `_env_extra` 合并之后，又用 webhook payload 的 head 无条件写
   `GRAPE_REVIEW_HEAD_SHA`，权威值被滞后 payload 覆盖。
3. PR 订阅路径直接经 `_enqueue_pipeline_task` 建任务，不经过 A2A 派发，因此需要
   在 env 注入侧对 inspector（qa）以 `pulls.get:head.sha` 为准。

## 行为

1. `apply_a2a_sha_authority`：权威 `delivery_sha` 可用时**覆盖**写入
   `GRAPE_REVIEW_HEAD_SHA` / `GRAPE_REVIEW_HEAD_REF`，并写
   `GRAPE_REVIEW_HEAD_SHA_SOURCE=pulls.get:head.sha`。
2. `_inject_issue_pr_env`：已有权威值优先，不再被 payload 覆盖；未经过 A2A 派发的
   inspector 任务调用 `resolve_pr_head_from_api` 取实时 head（不覆盖已有权威值）。
3. 解析失败降级：保留 payload 初值，`GRAPE_REVIEW_HEAD_SHA_SOURCE` 标注
   `payload:degraded:<reason>`，派发不中断。
4. `GRAPE_DELIVERY_SHA` 注入与 `GRAPE_REVIEW_HEAD_SHA` 同源：direct/worker 建树
   都从该 env 取 `delivery_sha`，对齐成功后写入 `GRAPE_DELIVERY_SHA`。

## 验收

- [ ] 权威 `delivery_sha` 可用时任务 env 不再停留在旧 payload head。
- [ ] PR 订阅等未经过 A2A 的 QA 任务以 `pulls get` 的 head.sha 为准。
- [ ] `pulls get` 失败降级保留旧值且显式标注，不静默放行。
- [ ] 单测覆盖 env 取值来源及 `GRAPE_DELIVERY_SHA` 同源。
- [ ] 现有测试回归通过。

## 范围外

- 不改 PR 订阅触发规则；不重构 worktree 物化；不做历史事件回填。
# Spec: Issue #6715 — trigger_pipeline=false 全链 no-dispatch

## Objective
建单入口 `POST /api/issues/{owner}/{repo}` 接受 `trigger_pipeline=false` 后，平台内建单与
GitCode Issue 同步照常完成，但后续 `issue_opened`（VCS 回投回声或派发入口）不得拉起
默认场景。挂单保持 `stage=created`、`events_count=0`、无 agent/runtime，直到用户显式触发。
外部建单超时降级到异步补挂时，该意图必须沿补挂行持久化，补挂完成后仍保持挂单，不得被后台
finalize 拉起。

## Scope
- In：建档时把 no-dispatch 意图持久化到 `issue.no_dispatch`；`issue_opened` 的 webhook 接入
  与 `event_pipeline.run_pipeline` 派发入口统一读取该标记，命中即跳过并写 `event_skipped`
  审计；挂单显式触发（`trigger_pending_issue_pipeline`）清除标记，失败回滚时恢复标记；
  外部建单超时降级把 `trigger_pipeline` 持久化到 `grape_t_issue_external_sync`，补挂
  finalize 读回意图并按 false 保持 `stage=created`、跳过 `run_pipeline`。
- Out：不改造流水线节点编排、场景推荐与 Agent 执行逻辑；不改变 `trigger_pipeline=true`
  的既有建单/派发行为。

## Acceptance Criteria
- [x] AC-1：`trigger_pipeline=false` 建单后 60 秒内 `stage=created`、`events_count=0`、无 agent/runtime。
- [x] AC-2：`trigger_pipeline=true` 仍正常建单并派发。
- [x] AC-3：无需调用 `POST /api/issues/{id}/cancel`，不会出现 `agents_cancelled`。
- [x] AC-4：显式触发挂单后正常入链，且后续 issue_opened 不再被标记拦截。
- [x] AC-5：新增回归测试覆盖上述路径；外部建单超时降级 + `trigger_pipeline=false` 补挂完成后
  仍保持 `stage=created`、不派发。
# Issue #5304 Spec — worker 派发链静默失败修复

## Objective

修复三处静默失败，恢复派发链可观测性与自动闭环：

1. coding 完成后 QA 自动派发失败不再静默停留 `stage=coding/status=processing`；
2. PR merged 事件自动回写关联需求单状态，消除人工 confirm-done 依赖；
3. 终态单（cancelled/failed）cancel+resume 后追补用户消息按 seq 去重补投。

## Scope

- QA 派发失败：显式 failed + 退避重试 + Issue 可见告警。
- PR merged：自动回写 `status=pending_review`（不改 stage，保留 QA→SRE 部署链）。
- 终态追补消息：cancelled/failed 期间用户评论落待补投事件，resume 时按 seq 去重补投。

## Acceptance Criteria

- [x] 复现 coding completed 但 QA 未派发 → 需求显式 failed，并安排重试与告警；
- [x] PR merged 到达后需求单状态自动回写 pending_review（幂等）；
- [x] 终态单 cancel+resume 后追补消息可被对应 agent 接收，按 seq 去重不重复投递；大批量按合并上下文 ≤1800 分批派发、条条整条纳入不截断，仅标记成功批次的 seq；
- [x] 三类行为均有失败日志/告警，不再静默；
- [x] 现有相关测试通过，新增测试覆盖三类场景。

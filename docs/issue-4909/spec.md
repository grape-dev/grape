# Spec: Issue #4909 — 平台 A2A 派发/调度幂等改造

> 目标分支：`weekly-mys` | 类型：Bug / P1 | 来源：Issue #4909 Spec v2（评论 204769058）

## 目标

补齐平台 A2A 派发/调度链路的幂等与一致性保护：同 Issue 同 payload 重复派发只执行
一次；closed Issue 拒绝派发；并发派发下 run_id/task_id 唯一可追溯；detail / events /
派发台账的时间戳与附件计数同口径。

## 范围

### In Scope
1. A2A 派发入口按 fingerprint（repository + issue_number + agent + payload 规范化摘要）
   幂等去重，重复事件幂等返回已有事件或合并为重试，不新建第二个 task。
2. 目标 Issue 已 closed 时拒绝派发并返回明确状态，落 `event_skipped(reason=issue_closed)`，
   禁止静默建任务（含跨流水线）。
3. 并发（≥2 路）派发下 fingerprint 台账 `UNIQUE(repo_key, fingerprint)` 原子占位；
   `run_id` 条件 UPDATE 原子分配；`task_id` 撞号重试，保证唯一可追溯。
4. `issues detail` / `issues events` / 派发台账共用 `normalize_event_time` 时间口径；
   detail 附件计数与列表卡片同源（仓库级批量附件映射）。
5. 上述四类回归测试。

### Out of Scope
- 不改 Agent 侧技能逻辑与业务语义；
- 不批量清理历史重复 task（仅保证新派发幂等）；
- 不复用 / 改写 #4385 PR 评审去重键（`prrev:` / `_pr_review_dedupe_keys`）。

## 关键设计

| 决策 | 选择 | 理由 |
|---|---|---|
| 幂等键 | `a2afp:<sha256(repository\|issue\|agent\|canonical payload)>` | 纳入 payload 摘要，避免不同请求被误合并 |
| 易变字段 | 摘要剔除 source_seq/时间戳/idempotency_key/force/queue/run_id 等 | 相邻 1s 同 payload 只因元数据不同不应算新请求 |
| 重复处置 | 已完成 → 幂等返回原事件（duplicate_key / duplicate_fingerprint）；活跃态沿用 #1667/#1770 既有三态 | 保持对外 reason 契约不回归 |
| 并发唯一 | 台账 `UNIQUE(repo_key, fingerprint)` + INSERT 冲突复查 + 窗口过期条件 UPDATE 抢占 | 应用层查重在多进程下不可靠 |
| closed 判定 | 运行库 `issue.status` 优先，其次 VCS 实时 state；读失败 fail-open | VCS 权威，读抖动不误杀在途派发 |
| 台账过期/失效 | 事件被清理或 failed/cancelled/timeout → 回收占位允许重派 | 失败可重试、清理后不永久阻塞 |
| 时间/附件口径 | 单一 `normalize_event_time` + 仓库级批量附件映射 | 消除 detail/list/events 分裂 |

## 验收标准

- [x] 同一 Issue 相邻 1s 内两次相同 payload：只产生一个 task，第二次幂等返回已有事件。
- [x] 已 closed 的 Issue 发起 a2a_event：返回明确拒绝/跳过状态，且不创建任务。
- [x] 并发 ≥2 路提交派发：fingerprint 台账只允许一路占位，run_id/task_id 唯一可追溯。
- [x] 同一事件在 issues detail / events / 台账中的时间戳与附件计数一致。
- [x] 补幂等去重 / closed 拦截 / 并发唯一 / 口径一致四类回归用例。
- [x] 既有 A2A 派发/门禁/排队测试基线不回归。
# Spec: Issue #6696 — unknown_termination（SIGTERM/SIGHUP）失败归因与幂等重派

> 基线：weekly-mys | 优先级：P1 | 类型：bug

## Objective

worker 侧信号终止（SIGTERM -15 / SIGHUP -1）导致的 `unknown_termination` 目前只透传信号名，
result 仅剩半截工作文本。本单补齐可查询归因，并对可自动恢复的来源默认幂等重派一次。

## In Scope

- 信号终止归因：`termination_signal`、`termination_source`
  （`upgrade_restart` / `external_kill` / `silent_timeout_sigterm` / `unknown`）、
  worker 上下文（升级窗口、`oom_score`、父进程链、worker 版本）。
- 归因落 `agent_tasks.errors`（结构化条目）与事件 `failure_info`，CLI/事件详情可查。
- 可恢复判定：`silent_timeout_sigterm` 默认重派一次；
  去重靠任务行状态与重试上限（回队后 `queued`、`attempts` 达上限即不再回队），
  不引入独立幂等键。
- `upgrade_restart` 仅供归因与统计：它只在升级窗口内产出，而升级窗口内一律抑制重派，
  窗口内任务由升级流程自身恢复，不走本链路自动重派。
- worker 批量升级窗口内跳过可恢复判定并记录原因。
- 重派判定条目按来源维度可统计（`TERMINATION_REDISPATCH`）。

## Out of Scope

- 不改超时链路既有语义、不新增 worker 升级机制、不覆盖引擎退出码/读路径归因。
- 不新增前端页面。

## Acceptance Criteria

- unknown_termination 失败条目含 `termination_source` 与 worker 上下文，可经事件详情/CLI 查询。
- 可恢复终止（`silent_timeout_sigterm`）默认重派一次，重派结果可按来源统计。
- 升级窗口内的 `upgrade_restart` 仅归因统计，不触发重派。
- 任务回队后（`queued`）或 `attempts` 达上限时，迟到的重复上报不再重派、不写终态。
- 升级窗口内不触发可恢复重派，并记录跳过原因。
- 24h 内同类终态失败 ≤1 条（运维指标，非代码时间窗）：由「白名单来源最多重派一次 +
  `TERMINATION_REDISPATCH` 判定条目按来源可统计」保证，用日志/指标观测同一来源的
  `action=requeued` 与终态失败分布，不在代码里做 24h 去重窗口。
- 现有测试通过；新增测试覆盖归因映射、幂等重派、升级窗口抑制。
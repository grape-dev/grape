# Issue #6822 Spec：探活 404 熔断观测 + 批次可配（对齐 Issue #6876 基线）

## 背景与基线对齐

目标基线（Issue #6876）已移除探活路径的双信号 404 删除与级联清理：
`_probe_stale_repos` 只做可达性留痕与 webhook 待修复标记，托管行删除的唯一入口
是 owner/管理员显式解除托管或上游权威 repo-deleted 事件。本改动不重新引入任何
探活删除路径，只把原来的「整轮 return 保险丝」收敛为可观测异常信号。

## 需求行为

1. 探活 404 仅记录与观测，不删除托管行、不调用级联清理。
2. 熔断判定：单轮不可达仓数量超过批次上限（默认 2，可经环境变量
   `PROBE_STALE_BATCH` 覆盖并夹取到 `1..PROBE_STALE_BATCH_MAX`）时命中保险丝。
3. 熔断可观测：
   - 经 `src/domains/insight/observability/events.py` 的
     `bus.publish(Event(type=..., payload=...))` 发布 `probe_stale_fuse` 事件，
     payload 含 `stale_count`、`batch`、`pending`、`repos`，`repos` 每项含
     `repo_key`、`user_token_404`、`bot_token_404`；
   - 指标 `probe_stale_fuse_total`（熔断计数）、`probe_stale_pending`（当前待处理数）；
   - 审计事件 `probe_stale_fuse`，detail 与事件 payload 同口径。
4. 未熔断轮次不发布熔断事件，只刷新 `probe_stale_pending`（无不可达仓时归零）；
   webhook 待修复分支照常执行。

## 验收标准

- 单轮不可达仓超过批次上限时发布一条事件总线事件，payload 含 4 个字段与逐仓两路信号。
- 熔断命中不调用级联清理、不删除托管行；webhook 丢失仓仍被置 `webhook_missing`。
- 批次默认 2，环境变量可覆盖并夹取在 `1..PROBE_STALE_BATCH_MAX`。
- 指标可注册且取值可测；非熔断/收敛轮次 `probe_stale_pending` 归零。

## 范围外

探活删除托管行与级联清理（Issue #6876 已禁止）；token 全局失效健康度判据重构；
DDL/Schema 变更。

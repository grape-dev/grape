# Spec — Issue #4444（token 轮换回写不得把 env_extra 信封降级为明文）

> 来源：Issue #4444 Spec（评论 203939550）。本文件是 coding 侧落地版本，只补代码级事实，不改验收口径。

## Objective

`agent_tasks.env_extra` 承载 `GRAPE_SESSION_TOKEN`、关联仓 token 等活凭据，落库必须是
`enc:v1:` 信封。任何写路径（尤其 token 轮换回写）不得把信封降级为明文；存量明文行要能被
周期增量修复，且降级可观测（指标 + 告警）。

## 现状核对（分支 `arch-weekly-11-ljt` @ baf22d4d3）

Issue #3770 已交付并合入本基线，写入侧收口已在位：

| 项 | 现状 |
|----|------|
| `sync_task_session_token` 回写 | 已改走 `_encrypt_env_extra_for_write`；加密失败 fail-closed（回滚 + 撤销新 token + `write_refused`），不落明文 |
| direct/failed 快照 | 已走信封，加密失败回退空串 |
| 读侧自愈 | `decrypt_env_extra` 命中明文行就地加密回写，CAS 幂等 |
| 指标 | `grape_env_extra_plaintext_rows_total{outcome}` 事件计数 |

本 Issue 剩余缺口（#3770 未覆盖）：

1. 存量明文重加密只在启动迁移 `202611220003` 执行一次；迁移盖章后新出现的明文行
   （老进程/异常路径）不会自动再修复——Issue 要求**周期增量重加密**。
2. 缺少「当前明文行数」可查询指标；验收要求 `env_extra_plaintext_rows_remaining` 可查询且
   1 小时增量恒 0。现有 counter 只计事件，不能直接读当前存量。
3. 读侧告警按 `(host, 行类型)` 聚合，未按行去重、未带 agent 归属。

## Scope

**In**：周期增量重加密（有界批）、明文行数量 Gauge + 告警规则、读侧按行去重并附
task/agent 归属、回归用例与文档。

**Out**：#2423 信封加密方案重构、#4367 `kid=dev` 解封、#4422 env 读侧越权、
写入侧收口本身（#3770 已交付，本 Issue 仅回归验证）。

## Technical Approach

1. 把 `_fn_migrate_env_extra_encryption` 的批处理抽成 `_reencrypt_env_extra_batch`，迁移
   循环复用；新增 `sweep_env_extra_plaintext_rows` 每次有界（默认 10×1000 行）执行增量
   加密并统计剩余明文行数。
2. `insight/observability` 新增 Gauge `grape_env_extra_plaintext_rows_remaining`（当前存量），由
   sweep 刷新；`deploy/alerts.yml` 新增 `GrapeEnvExtraPlaintextRows`（>0 持续 30m）。
3. runtime scheduler 每 3600s 尝试一次（分布式锁串行），不依赖进程重启。
4. 读侧告警节流 key 从 `(host, 行类型)` 细化为 `(host, 行类型, 行 id)`——同一任务每小时
   最多 1 条，文案附 `agent`；无行 id 的读点仍按 `*` 聚合。
5. 加密失败行保留原值，计入 `heal_failed`，下个周期重试。

## Acceptance Criteria

- [ ] 单测：`sync_task_session_token()` 后该任务 `env_extra` 以 `enc:v1:` 开头（#3770 回归）。
- [ ] 单测：加密不可用时不回写明文、返回空串、计数 `write_refused`（#3770 回归）。
- [ ] 单测：`sweep_env_extra_plaintext_rows()` 修复明文行，Gauge `grape_env_extra_plaintext_rows_remaining` 降为 0。
- [ ] 单测：加密失败行保留原值、Gauge 反映剩余行数、周期任务可重试。
- [ ] 单测：同一任务重复读只告警一次，换任务/换主机各自可观测，文案含 agent 且不含值。
- [ ] 既有 `tests/runtime/test_issue_3770_env_extra_plaintext.py` 全绿。

## Risks & Mitigations

| 风险 | 缓解 |
|------|------|
| 周期扫描压力 | 有界批（默认 1000/批、最多 10 批）+ 1h 间隔 + 分布式锁 |
| 加密持续失败行每轮重试 | keyset 仅保证单轮不重复；失败行保留原值，指标可见 |
| 告警按行后条数上升 | 每个任务每小时 ≤1 条，且总量受明文行数收敛约束 |
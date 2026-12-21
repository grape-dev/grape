# Plan: Issue #6670

## 关键设计
| 项 | 选择 | 理由 |
|---|---|---|
| 短期黑名单 | 复用 `agent_runtimes.circuit_open_until` + `healthy=0` | 认领/派发同尺排除，跨主控共享，到期自动恢复 |
| 黑名单原因 | `no_session:` 前缀 + 独立冷却（默认 120s，封顶 600s） | 与后端不可用区分，窗口短于普通熔断 |
| 恢复预算 | 新增 `agent_tasks.recovery_attempts` | no-session 与 no-progress 共用同一计数，避免各自上限叠加 |
| 改派范围 | `runtime_id=0` + 保留/回填 `pool_tag`/`pool_agent_type`，清空显式池并标记 `degraded` | 与既有重派降级口径一致，保证可被其它引擎认领 |
| 落点 | `sweep_no_session` + `recover-orphans` 无会话分支 + no-progress 重派 | 覆盖两条会判死的无会话路径 |

## 兼容性
- 新列由 `runtime/schema_ddl` 新装库直带、存量库走注册式迁移 `202612140002`。
- 旧库缺列时回退原有 `attempts` 判定，不改变历史行为。
- 黑名单写与回队在同一事务提交，避免中间窗口被坏引擎重新认领。

## 风险与缓解
- 黑名单误伤瞬态引擎：TTL 到期自动恢复，成功执行/探活亦可提前清熔断。
- 统一预算拉长恢复轮次：预算耗尽仍落终态，且队列 900s 安全网保留。

# Issue #5119 Spec — 同 Issue 同阶段跨通道在跑互斥与幂等去重

- 目标分支：`weekly-mys`
- 优先级：P1
- 来源：Spec 评论 #205310544（issue 阶段可开发性分析）

## Objective

在同一 Issue + 同一 agent 阶段维度，对 `issue_updated` 与 `a2a_event->issue`
两条触发通道引入在跑互斥与幂等去重，保证重复触发只实际执行一次，消除重复
Spec/评级评论与重复 A2A 交办。

## 现状与缺口

1. `src/domains/runtime/event_store.py` 已有 `event_active_guard`
   （`PRIMARY KEY (repo_key, issue_id, agent_type)`）+ `claim_event_guard` /
   `release_event_guard`，跨进程原子抢占。
2. `src/domains/runtime/pipeline/event_pipeline.py` 的落库去重块显式
   「豁免：a2a_event（已有自己的去重）」，a2a 通道完全绕过该守卫。
3. `src/api/a2a_dispatch_idempotency.py`（#4909）的 fingerprint 幂等只按
   payload 摘要去重，不覆盖 `issue_updated` 与 `a2a_event` 双通道。

因此 `issue_updated` 抢到守卫后，`a2a_event` 仍可新起 runtime；反之
`a2a_event` 在跑时也不持有守卫，`issue_updated` 无从感知。

## Scope

### In Scope
- 派发入口统一复用/扩展 `event_active_guard`，在 `(repo, issue_id, agent_type)`
  维度做原子在跑抢占；在跑期新触发默认「跳过并复用已有执行 + 留痕」。
- 移除 `event_pipeline` 对 `a2a_event` 的无条件守卫豁免（保留评论族豁免）。
- `a2a_event` 派发 issue 阶段前校验同阶段是否已有在跑事件（含 `issue_updated`）。
- 排队 a2a drain 补派前同样做守卫抢占，避免绕过互斥。
- 调度/巡检层周期检测同 `(repo, issue, agent)` 并发 running/dispatched 窗口，
  写告警日志 + `event_skipped` 审计。

### Out of Scope
- 智能推荐双路径重复派发（#5061，阶段不同）。
- 跨 Issue、跨阶段调度策略调整。
- 新增外部依赖或独立调度服务。

## Acceptance Criteria
- [ ] 同一 Issue 同阶段重复触发时不再出现两个重叠 running runtime，
      在跑期新触发被跳过并复用已有执行（带审计）。
- [ ] `issue_updated` 与 `a2a_event` 双通道对同一 Issue 同阶段只实际执行一次。
- [ ] 去重命中返回已有事件 seq（`existing_seq`）。
- [ ] 并发 running 窗口有告警/审计记录可查询。
- [ ] 现有测试通过，新增并发去重测试覆盖跨通道双向互斥。

## 设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 在跑去重载体 | 复用 `event_active_guard` | 已有跨进程唯一约束与终态/TTL 释放，最小改动 |
| 重复触发策略 | 跳过并复用已有执行 | 避免重复产物，Spec 默认口径 |
| 去重键粒度 | `(repo, issue_id, agent_type)` | 同 Issue 不同阶段可并行 |
| 陈旧守卫 | 绑定事件已终态/缺失则自动回收重试；超龄 seq=0 在抢占路径 in-band 回收 | 防止旁路终态/崩溃残留守卫长期阻塞 |
| `force=true` 与在跑守卫冲突 | **设计豁免**：照常派发第二条 running 事件，但落 `event_skipped(reason=force_stage_guard_override)` 审计 | force 是显式人工越权开关，静默拒绝会断链；保留审计使重叠可追溯 |
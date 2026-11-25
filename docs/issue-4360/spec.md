# Issue #4360 Spec — allow_queue 接管 + F11 窗口治理

## Objective
让本地绑定引擎能接管当前 stage 的 queued 节点，并通过可配置的派发前 hold 窗口消除 F11
分钟级接管竞态；默认关闭，显式请求才启用，未启用时行为与现状逐字节一致。

## Scope
### In Scope
- request 级 `allow_queue`（默认 false；请求体 / 环境变量显式开启）。
- 当前 stage 的 queued 节点可被绑定引擎接管，事件与 task 状态保持一致。
- 占位 task（`event_type=__takeover_placeholder__`）默认对 `claim_by_tag` 不可见。
- 场景节点 `engine_runtime_ids` 命中本机时派发前 hold + 预派发通知，窗口阈值可配置且有下限。
- 窗口错过：running 时返回 hold 引导；节点已终态返回 `window_passed`。
- `active_key`（确定性派生）+ task 状态原子 UPDATE 保证单通道；placeholder 状态作为 CAS 载体。
- 本地 claimer 在 allow_queue 开启时以 `allow_queue=True` 接入同一认领链。

### Out of Scope
- #3913 / #3910（已修）。
- 云端调度策略重写、管理台 UI 大改、跨 stage 接管。
- 新增数据库表/列。

## Behavior
1. `claim_by_tag(..., allow_queue=False)`：原有候选集不变，并显式排除 placeholder。
2. `claim_by_tag(..., allow_queue=True)`：额外纳入绑定到本机的 placeholder，认领前校验：
   - 节点 current stage 必须等于目标角色（stage 不可判定/读取失败 → fail-closed 拒绝接管）；
   - hold 窗口未过期；
   - 同一 event_seq 无更早的非 cancelled placeholder（先到先得单通道，防止首个完成后重复执行）。
   校验失败则跳过并继续尝试下一个任务；认领成功仍是 `UPDATE ... WHERE status='queued'` 原子 CAS。
   认领端 `allow_queue` 由环境开关 `GRAPE_ALLOW_QUEUE_TAKEOVER` 控制（默认关）。
3. 派发前 hold：`run_a2a_dispatch` 在显式 `allow_queue` 下，若场景节点 `engine_runtime_ids`
   与本机在线 direct 引擎有交集：
   - 事件已终态 → 返回 `skipped/window_passed`，不重复派发；
   - placeholder 已 running → 返回 `held/hold_running` + 引导文案；
   - placeholder 在窗口内 queued → 返回 `held/already_held`（幂等）；
   - 无 placeholder → 创建 placeholder（queued + pool_engine_ids=[本机]）并返回 held；
   - placeholder 已过期 → 标记 cancelled 后放行正常派发（窗口已过不阻塞主链路）。
4. 默认关闭：请求级 `allow_queue=false` 时不创建 placeholder；环境变量未开启时本地 claimer 不认领 placeholder，均不改变任何派发/认领行为。

## Acceptance Criteria
- [ ] `allow_queue=true` 时当前 stage 的 queued placeholder 可接管，事件/task 状态一致。
- [ ] placeholder 在默认（allow_queue=false）下对 `claim_by_tag` 不可见。
- [ ] `engine_runtime_ids` 命中本机时派发前 hold，窗口 ≥ 阈值（下限 10s）。
- [ ] 节点已终态时明确返回 `window_passed`，客户端不反复重试。
- [ ] 默认关闭，未显式请求行为与现状一致。
- [ ] 本地/云端并发下仅一个通道成功（原子 CAS，后到者拿不到任务）。
- [ ] 现有测试通过，新增测试覆盖上述场景。
